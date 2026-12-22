from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

_PHASE, _FILE = "handoff", "handoff.json"
_ENV = ("ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN")
_MAX_BYTES = 1_048_576
_OP_RE = re.compile(r'"operationId"\s*:\s*"([^"\\]+)"')
_LEAD = (
    "Run the following command, wait until it ends, and report its last lines. "
    "Because the caller may still hold the run lock, if the command ends with run_busy, "
    "wait 15 seconds and run it again, at most 8 times.\n\n"
)


def _ready(env: Mapping[str, str]) -> bool:
    return all(isinstance(env.get(k), str) and env[k].strip() for k in _ENV)


def _load(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or len(raw) > _MAX_BYTES:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _save(path: Path, doc: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes((json.dumps(dict(doc), sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"))
    tmp.replace(path)


def _clear(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _parse(text: str) -> Optional[Dict[str, Any]]:
    blob = (text or "").strip()
    if not blob or len(blob.encode("utf-8", errors="replace")) > _MAX_BYTES:
        return None
    try:
        doc = json.loads(blob)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _run_out(raw: Any) -> Tuple[Optional[int], str, str]:
    if hasattr(raw, "returncode"):
        rc = getattr(raw, "returncode")
        return rc, str(getattr(raw, "stdout", "") or ""), str(getattr(raw, "stderr", "") or "")
    return (raw[0], str(raw[1] or ""), str(raw[2] or "")) if isinstance(raw, tuple) and len(raw) >= 3 else ((raw if isinstance(raw, int) else None), "", "")


def _err_code(doc: Mapping[str, Any]) -> Optional[str]:
    err = doc.get("error")
    cand = err.get("code") if isinstance(err, Mapping) else err if isinstance(err, str) else doc.get("code")
    return cand.strip() if isinstance(cand, str) and cand.strip() else None


def _effects(doc: Mapping[str, Any]) -> bool:
    err = doc.get("error")
    data = err.get("data") if isinstance(err, Mapping) else None
    return doc.get("effectsApplied") is True or (isinstance(err, Mapping) and (err.get("effectsApplied") is True or (isinstance(data, Mapping) and data.get("effectsApplied") is True)))


def _op_id(stdout: str, stderr: str) -> Optional[str]:
    for chunk in (stdout, stderr):
        doc = _parse(chunk)
        if isinstance(doc, Mapping):
            for part in (doc, doc.get("result"), doc.get("error")):
                if isinstance(part, Mapping):
                    op = part.get("operationId")
                    if isinstance(op, str) and op.strip():
                        return op.strip()
        for m in _OP_RE.finditer(chunk or ""):
            if m.group(1).strip():
                return m.group(1).strip()
    return None


def _ok_ids(doc: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    if doc.get("ok") is not True:
        return None, None
    res = doc.get("result")
    if not isinstance(res, Mapping):
        return None, None
    op = res.get("operationId")
    out = res.get("outcome")
    sid = out.get("sessionId") if isinstance(out, Mapping) else None
    if isinstance(sid, str) and sid.strip() and isinstance(op, str) and op.strip():
        return sid.strip(), op.strip()
    return None, None


def _argv(journal: Mapping[str, Any], agent: str, prompt: str, retry: Optional[str]) -> list[str]:
    checkout = journal.get("checkout")
    if not isinstance(checkout, str) or not checkout:
        raise ValueError("journal_checkout_missing")
    cmd = ["orca", "agent", "launch", "--environment", "local", "--worktree", f"path:{checkout}", "--agent", agent, "--prompt", prompt]
    if retry:
        cmd += ["--retry-launch", retry]
    return cmd + ["--json"]


def _out(status: str, reason: str, resume: str) -> Dict[str, Any]:
    updates = {"status": status, "reason": reason, "next_command": resume}
    return {"phase": _PHASE, "status": status, "reason": reason, "next_command": resume, "updates": updates}


def run(run_dir: Path, journal: dict, *, deps) -> dict:
    env = deps.env if isinstance(deps.env, Mapping) else {}
    if _ready(env):
        return _out("done", "session_env_present", "")

    path = run_dir / _FILE
    handoff = _load(path)
    resume = deps.resume_command(journal)
    prompt = _LEAD + resume

    retry_op: Optional[str] = None
    if isinstance(handoff, Mapping):
        sid = handoff.get("session_id")
        if isinstance(sid, str) and sid.strip():
            reason = f"handed_off:{sid.strip()}"
            return _out("waiting", reason, resume)
        if handoff.get("intent") is True:
            op = handoff.get("operation_id")
            if isinstance(op, str) and op.strip():
                retry_op = op.strip()
            else:
                return _out("refused", "handoff_start_unknown", resume)

    argv = _argv(journal, deps.agent, prompt, retry_op)
    if not isinstance(handoff, Mapping) or handoff.get("intent") is not True:
        _save(path, {"intent": True})

    rc, stdout, stderr = _run_out(deps.run(argv))
    doc = _parse(stdout) or _parse(stderr)
    sid, op_id = _ok_ids(doc) if isinstance(doc, Mapping) else (None, None)
    if sid and op_id:
        _save(path, {"intent": True, "session_id": sid, "operation_id": op_id})
        return _out("waiting", f"handed_off:{sid}", resume)

    if isinstance(doc, Mapping) and doc.get("ok") is False:
        code = _err_code(doc) or (f"orca_launch_exit_{rc}" if rc else "orca_launch_refused")
        if not _effects(doc):
            _clear(path)
        elif (lost := _op_id(stdout, stderr)):
            _save(path, {"intent": True, "operation_id": lost})
        return _out("refused", code, resume)

    if lost := _op_id(stdout, stderr):
        _save(path, {"intent": True, "operation_id": lost})
    reason = "handoff_launch_failed" if rc not in (None, 0) else "handoff_launch_unparsed"
    return _out("refused", reason, resume)