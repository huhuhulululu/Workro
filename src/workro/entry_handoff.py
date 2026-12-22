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
    return all(isinstance(env.get(k), str) and env[k] for k in _ENV)


def _load(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return _parse(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return {}  # An unreadable receipt cannot rule out an earlier launch.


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
    if isinstance(raw, tuple) and len(raw) >= 3:
        return raw[0], str(raw[1] or ""), str(raw[2] or "")
    return raw if isinstance(raw, int) else None, "", ""


def _err_code(doc: Mapping[str, Any]) -> Optional[str]:
    err = doc.get("error")
    cand = err.get("code") if isinstance(err, Mapping) else err if isinstance(err, str) else doc.get("code")
    return cand.strip() if isinstance(cand, str) and cand.strip() else None


def _confirmed_no_effects(doc: Mapping[str, Any]) -> bool:
    err = doc.get("error")
    data = err.get("data") if isinstance(err, Mapping) else None
    parts = [part for part in (doc, err, data, doc.get("result")) if isinstance(part, Mapping)]
    flags = [part["effectsApplied"] for part in parts if "effectsApplied" in part]
    return bool(flags) and all(flag is False for flag in flags) and not any(
        part.get("effects") or part.get("residualResources") for part in parts
    )


def _key_at_depth(value: Any, key: str) -> bool:
    if isinstance(value, Mapping):
        if key in value:
            return True
        return any(_key_at_depth(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_key_at_depth(item, key) for item in value)
    return False


def _effects_applied_absent(value: Any) -> bool:
    if isinstance(value, Mapping):
        if "effectsApplied" in value:
            return False
        return all(_effects_applied_absent(v) for v in value.values())
    if isinstance(value, list):
        return all(_effects_applied_absent(item) for item in value)
    return True


def _confirmed_no_start(rc: Optional[int], stdout: str, stderr: str, retry_op: Optional[str]) -> bool:
    if retry_op is not None:
        return False
    if rc != 1 or stderr:
        return False
    doc = _parse(stdout)
    if not isinstance(doc, Mapping) or doc.get("ok") is not False:
        return False
    err = doc.get("error")
    if not isinstance(err, Mapping):
        return False
    code = err.get("code")
    if code not in ("selector_not_found", "invalid_argument"):
        return False
    for forbidden in ("operationId", "sessionId", "result"):
        if _key_at_depth(doc, forbidden):
            return False
    if not _effects_applied_absent(doc):
        return False
    if _op_id(stdout, stderr):
        return False
    return True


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
        op = handoff.get("operation_id")
        if handoff.get("intent") is not True or not isinstance(op, str) or not op.strip():
            return _out("refused", "handoff_start_unknown", resume)
        retry_op = op.strip()

    argv = _argv(journal, deps.agent, prompt, retry_op)
    if handoff is None:
        _save(path, {"intent": True})

    rc, stdout, stderr = _run_out(deps.run(argv))
    doc = _parse(stdout) or _parse(stderr)
    sid, op_id = _ok_ids(doc) if isinstance(doc, Mapping) else (None, None)
    if sid and op_id:
        _save(path, {"intent": True, "session_id": sid, "operation_id": op_id})
        return _out("waiting", f"handed_off:{sid}", resume)

    if isinstance(doc, Mapping) and doc.get("ok") is False:
        reason = _err_code(doc) or (f"orca_launch_exit_{rc}" if rc else "orca_launch_refused")
        if _confirmed_no_effects(doc):
            if retry_op is None:
                _clear(path)
            return _out("refused", reason, resume)
        if _confirmed_no_start(rc, stdout, stderr, retry_op):
            if retry_op is None:
                _clear(path)
            return _out("refused", reason, resume)
    else:
        reason = "handoff_launch_failed" if rc not in (None, 0) else "handoff_launch_unparsed"
    if retry_op is None and (lost := _op_id(stdout, stderr)):
        _save(path, {"intent": True, "operation_id": lost})
    return _out("refused", reason, resume)
