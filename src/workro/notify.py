"""Write run reports and notify the Orca session that started a run."""

from __future__ import annotations

import hashlib, json, math, os, re, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, TextIO, Tuple, Union

from .accept_core import _redact_error_text

__all__ = ("origin_from_env", "write_report", "notify", "SESSION_BOT_FILENAME")

DEFAULT_TIMEOUT_S = 30.0
SESSION_BOT_FILENAME = "session_bot.json"
_SESSION_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_REQUIRED = ("phase", "state", "reason", "repo")
_OPT_STR = ("head", "merge_commit", "resume_command", "next_step")
_ALLOWED = frozenset((*_REQUIRED, "pr", *_OPT_STR, "hosts"))
_HOST_KEYS = ("label", "commit", "drift", "release_hash")
_VALID_TYPES = frozenset({
    "status", "dispatch", "worker_done", "merge_ready",
    "escalation", "handoff", "decision_gate", "question",
})
_DEDUP_OUTCOMES = frozenset({"sent", "unknown"})
_ERROR_OUTCOMES = frozenset({"failed", "unknown"})
_ORIGIN_IS_CALLER = "origin_is_caller: origin matches the calling session"
_TOKEN_ENV_RE = re.compile(r"^ORCA_.*(TOKEN|CODE)", re.I)


def _valid_session_id(raw: Any, name: str, stderr: Optional[TextIO]) -> Optional[str]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str) and _SESSION_ID_RE.fullmatch(raw):
        return raw
    print(f"malformed session id: {name}", file=sys.stderr if stderr is None else stderr)
    return None


def origin_from_env(env: Optional[Mapping[str, str]] = None, *, stderr: Optional[TextIO] = None) -> Optional[str]:
    """Return the validated session id from ORCA_AGENT_SESSION_ID, or None.

    Reads no other environment variable. A malformed value counts as None and
    reports ORCA_AGENT_SESSION_ID by name to stderr without printing its value.
    """
    return _valid_session_id((os.environ if env is None else env).get("ORCA_AGENT_SESSION_ID"), "ORCA_AGENT_SESSION_ID", stderr)


def _check_str(val: Any, name: str) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{name}: expected str")
    if not val.strip():
        raise ValueError(f"{name}: must be non-empty")
    if _CTRL_RE.search(val):
        raise ValueError(f"{name}: control character not allowed")
    return val


def _check_int(val: Any, name: str, minimum: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        raise ValueError(f"{name}: expected int >= {minimum}")
    return val


def _check_hosts(raw_hosts: Any) -> List[Dict[str, Union[str, int]]]:
    if not isinstance(raw_hosts, (list, tuple)):
        raise ValueError("hosts: expected list or tuple")
    checked: List[Dict[str, Union[str, int]]] = []
    for idx, item in enumerate(raw_hosts):
        if not isinstance(item, Mapping):
            raise ValueError(f"hosts[{idx}]: expected mapping")
        for key in item:
            if not isinstance(key, str) or key not in _HOST_KEYS:
                raise ValueError(f"hosts[{idx}].{key!r}: unknown field")
        host: Dict[str, Union[str, int]] = {}
        for key in _HOST_KEYS:
            if item.get(key) is None:
                raise ValueError(f"hosts[{idx}].{key}: missing required field")
            val = item[key]
            host[key] = _check_int(val, f"hosts[{idx}].drift", 0) if (key == "drift" and isinstance(val, int) and not isinstance(val, bool)) else _check_str(val, f"hosts[{idx}].{key}")
        checked.append(host)
    return checked


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_written_line() -> str:
    stamp = _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"Written at {stamp} (UTC)\n"


def _render_report(fields: Mapping[str, Any]) -> str:
    if not isinstance(fields, Mapping):
        raise ValueError("fields: expected mapping")
    for key in fields:
        if not isinstance(key, str) or key not in _ALLOWED:
            raise ValueError(f"{key!r}: unknown field")
    req: Dict[str, str] = {}
    for key in _REQUIRED:
        if fields.get(key) is None:
            raise ValueError(f"{key}: missing required field")
        req[key] = _check_str(fields[key], key)
    pr = _check_int(fields["pr"], "pr", 1) if fields.get("pr") is not None else None
    opt = {k: _check_str(fields[k], k) for k in _OPT_STR if fields.get(k) is not None}
    hosts = _check_hosts(fields["hosts"]) if fields.get("hosts") is not None else []

    summary = f"{req['repo']} {req['phase']} {req['state']} ({req['reason']})"
    step = opt.get("next_step")
    first = f"{summary}; next: {step}{'' if step[-1] in '.!?' else '.'}" if step else f"{summary}."
    lines = [first, "", *(f"- {k}: {req[k]}" for k in ("repo", "phase", "state", "reason"))]
    if pr is not None:
        lines.append(f"- pr: #{pr}")
    lines.extend(f"- {k}: {opt[k]}" for k in _OPT_STR if k in opt)
    if hosts:
        lines.extend(["", "Hosts:", *(f"- {h['label']}: commit={h['commit']} drift={h['drift']} release_hash={h['release_hash']}" for h in hosts)])
    return "\n".join(lines) + "\n"


def _report_digest(fields: Mapping[str, Any]) -> str:
    return hashlib.sha256(_render_report(fields).encode("utf-8")).hexdigest()


def _atomic_write(dest: Path, text: str) -> None:
    os.makedirs(dest.parent, mode=0o700, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_report(run_dir: Union[str, Path], fields: Mapping[str, Any]) -> Path:
    """Validate fixed report fields and atomically write report.md (mode 0600).

    Required: phase, state, reason, repo. Optional: pr, head, merge_commit,
    hosts (label, commit, drift, release_hash), resume_command, next_step.
    Raises ValueError naming the field before touching report.md.
    """
    report_path = Path(run_dir) / "report.md"
    _atomic_write(report_path, _render_report(fields) + _utc_written_line())
    return report_path


def _read_record(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _redact_notify_error(text: str, env: Mapping[str, str]) -> str:
    scrubbed = _redact_error_text(text)
    for key, val in env.items():
        if not key.startswith("ORCA_"):
            continue
        if _TOKEN_ENV_RE.search(key) and isinstance(val, str) and val and val in scrubbed:
            scrubbed = scrubbed.replace(val, "[REDACTED]")
    line = " ".join(scrubbed.split())
    if len(line) > 400:
        line = line[:400]
    return line


def _proc_bytes(proc: Any, name: str) -> bytes:
    raw = getattr(proc, name, None)
    return raw if isinstance(raw, (bytes, bytearray)) else b""


def _orca_error_line(stdout: bytes, stderr: bytes) -> Optional[str]:
    for raw in (stdout, stderr):
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        err = parsed.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            message = err.get("message")
            if isinstance(code, str) and isinstance(message, str):
                return f"{code}: {message}"
        if parsed.get("ok") is False and isinstance(err, str):
            return err
    return None


def _send_once(argv: List[str], timeout_s: float, env: Mapping[str, str]) -> Tuple[str, Optional[str]]:
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout_s, env=dict(env), check=False)
    except subprocess.TimeoutExpired:
        return "unknown", "TimeoutExpired"
    except (OSError, ValueError) as exc:
        return "failed", type(exc).__name__
    stdout, stderr = _proc_bytes(proc, "stdout"), _proc_bytes(proc, "stderr")
    if proc.returncode == 0:
        try:
            parsed = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "unknown", (stdout.decode("utf-8", "replace").strip() or "invalid_json")
        if not isinstance(parsed, dict) or not parsed:
            return "unknown", (stdout.decode("utf-8", "replace").strip() or "empty_json")
        if parsed.get("ok") is False or parsed.get("error"):
            detail = _orca_error_line(stdout, stderr)
            return "failed", detail or "orca_refused"
        return "sent", None
    detail = _orca_error_line(stdout, stderr)
    if detail:
        return "failed", detail
    tail = (stdout or stderr or b"").decode("utf-8", "replace").strip()
    return "failed", tail or f"exit_{proc.returncode}"


def _unpack_send_result(raw: Union[str, Tuple[str, Optional[str]]]) -> Tuple[str, Optional[str]]:
    if isinstance(raw, tuple):
        return (raw[0], raw[1] if len(raw) > 1 else None)
    return str(raw), None


def _send_cli(argv: List[str], timeout_s: float, env: Mapping[str, str],
              *, bot_fallback: Optional[str] = None) -> Union[str, Tuple[str, Optional[str]]]:
    outcome, detail = _send_once(argv, timeout_s, env)
    if (outcome != "failed" or not bot_fallback or not detail
            or not detail.startswith("session_caller_unknown:")):
        return outcome, detail
    orca_cmd = argv[0]
    subj, body, msg_type = None, None, None
    for i, arg in enumerate(argv):
        if arg == "--type" and i + 1 < len(argv):
            msg_type = argv[i + 1]
        elif arg == "--subject" and i + 1 < len(argv):
            subj = argv[i + 1]
        elif arg == "--body-file" and i + 1 < len(argv):
            body = argv[i + 1]
    if not (msg_type and subj and body):
        return outcome, detail
    bot_argv = [orca_cmd, "orchestration", "send", "--to", f"bot:{bot_fallback}",
                "--type", msg_type, "--subject", subj, "--body-file", body, "--json"]
    bot_outcome, bot_detail = _send_once(bot_argv, timeout_s, env)
    if bot_outcome == "sent":
        return bot_outcome, f"address=bot:{bot_fallback}"
    return bot_outcome, bot_detail or detail


def _read_session_bot(run_dir: Path) -> Optional[str]:
    try:
        data = json.loads((run_dir / SESSION_BOT_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    bot = data.get("bot")
    return bot if isinstance(bot, str) and bot.strip() else None


def notify(
    run_dir: Union[str, Path], fields: Mapping[str, Any], origin: Optional[str], message_type: str,
    *, subject: Optional[str] = None, timeout_s: float = DEFAULT_TIMEOUT_S,
    env: Optional[Mapping[str, str]] = None, stdout: Optional[TextIO] = None, stderr: Optional[TextIO] = None,
    resumed_by_sweep: bool = False, same_session_to_stderr: bool = False,
) -> str:
    """Write report.md and notify the origin Orca session for this report.

    ``message_type`` has no default so the caller decides whether the origin
    has to act. A message of type ``status`` does not wake a bot, so a caller
    must not use ``status`` when somebody has to act.

    Records the outcome in notify.json beside report.md so a repeated call for
    the same report content skips sending after ``sent`` or ``unknown`` (and
    may send again after ``failed``). Returns ``same_session``, ``no_origin``,
    ``sent``, ``failed``, or ``unknown``; never raises for a failed send and
    never retries by itself.
    """
    if not isinstance(message_type, str) or message_type not in _VALID_TYPES:
        raise ValueError("message_type: unsupported value")
    if subject is not None:
        subject = _check_str(subject, "subject")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s: must be positive finite number")

    out, err = sys.stdout if stdout is None else stdout, sys.stderr if stderr is None else stderr
    environ = os.environ if env is None else env
    report_path = write_report(run_dir, fields)
    report_text = report_path.read_text(encoding="utf-8")
    digest = _report_digest(fields)
    record_path = report_path.parent / "notify.json"
    prior = _read_record(record_path)
    valid_origin = _valid_session_id(origin, "origin", err)
    caller = origin_from_env(environ, stderr=err)

    def _save(outcome: str, error: Optional[str] = None, address: Optional[str] = None) -> None:
        payload: Dict[str, Any] = {"message_type": message_type, "origin": valid_origin, "outcome": outcome, "report_sha256": digest}
        if outcome in _ERROR_OUTCOMES and error:
            payload["error"] = _redact_notify_error(error, environ)
        if address:
            payload["address"] = address
        try:
            _atomic_write(record_path, json.dumps(payload, sort_keys=True) + "\n")
        except OSError:
            print("failed to write notify.json", file=err)

    if valid_origin is None:
        outcome = "no_origin"
        out.write(report_text)
        if not (prior and prior.get("report_sha256") == digest and prior.get("outcome") in _DEDUP_OUTCOMES):
            _save(outcome)
        return outcome

    if valid_origin == caller:
        if resumed_by_sweep:
            if not (prior and prior.get("report_sha256") == digest and prior.get("outcome") in _DEDUP_OUTCOMES):
                _save("failed", _ORIGIN_IS_CALLER)
            return "failed"
        outcome = "same_session"
        (err if same_session_to_stderr else out).write(report_text)
        if not (prior and prior.get("report_sha256") == digest and prior.get("outcome") in _DEDUP_OUTCOMES):
            _save(outcome)
        return outcome

    if prior and prior.get("report_sha256") == digest and prior.get("origin") == valid_origin and prior.get("outcome") in _DEDUP_OUTCOMES:
        return str(prior["outcome"])

    raw_cmd = environ.get("ORCA_CLI_COMMAND")
    if raw_cmd is not None and (not isinstance(raw_cmd, str) or _CTRL_RE.search(raw_cmd)):
        outcome, detail = "failed", "invalid_orca_cli_command"
    else:
        orca_cmd = (raw_cmd or "").strip() or "orca"
        subj = subject if subject is not None else f"{fields['repo']} {fields['phase']} {fields['state']}"
        argv = [orca_cmd, "orchestration", "send", "--to", f"orca_session_id:{valid_origin}", "--type", message_type, "--subject", subj, "--body-file", os.path.abspath(str(report_path)), "--json"]
        bot = _read_session_bot(Path(run_dir))
        raw_result = _send_cli(argv, timeout_s, environ, bot_fallback=bot)
        outcome, detail = _unpack_send_result(raw_result)
    address = None
    if detail and detail.startswith("address="):
        address = detail.split("=", 1)[1]
        detail = None
    _save(outcome, detail, address)
    return outcome