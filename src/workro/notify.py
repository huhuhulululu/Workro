"""Write run reports and notify the Orca session that started a run."""

from __future__ import annotations

import hashlib, json, math, os, re, subprocess, sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, TextIO, Union

from .accept_core import _redact_error_text

__all__ = ("origin_from_env", "write_report", "notify", "SESSION_BOT_FILENAME")

DEFAULT_TIMEOUT_S = 30.0
SESSION_BOT_FILENAME = "session_bot.json"
_SESSION_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,63}\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_REQUIRED = ("phase", "state", "reason", "repo")
_OPT_STR = ("head", "merge_commit", "resume_command", "next_step")
_ALLOWED = frozenset((*_REQUIRED, "outcome", "pr", *_OPT_STR, "hosts"))
_HOST_KEYS = ("label", "commit", "drift", "release_hash")
_VALID_TYPES = frozenset({
    "status", "dispatch", "worker_done", "merge_ready",
    "escalation", "handoff", "decision_gate", "question",
})
_DEDUP_OUTCOMES = frozenset({"sent", "unknown"})
_ERROR_OUTCOMES = frozenset({"failed", "unknown"})
# Orca can have delivered a send that it did not answer, so one text is not repeated without end.
_MAX_UNANSWERED = 3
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


def _headline(fields: Mapping[str, Any]) -> str:
    """Name the repo and its outcome, or its phase and state if the report has no outcome."""
    outcome = fields.get("outcome")
    return f"{fields['repo']} {_redact_error_text(outcome) if outcome else fields['phase'] + ' ' + fields['state']}"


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
    req["reason"] = _redact_error_text(req["reason"])
    pr = _check_int(fields["pr"], "pr", 1) if fields.get("pr") is not None else None
    opt = {k: _check_str(fields[k], k) for k in _OPT_STR if fields.get(k) is not None}
    if "next_step" in opt:
        opt["next_step"] = _redact_error_text(opt["next_step"])
    hosts = _check_hosts(fields["hosts"]) if fields.get("hosts") is not None else []

    if fields.get("outcome") is not None:
        _check_str(fields["outcome"], "outcome")
    summary = f"{_headline(fields)} ({req['reason']})"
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
    hosts (label, commit, drift, release_hash), resume_command, next_step, and
    outcome, which replaces phase and state in the first line and the subject.
    Secrets in reason, next_step and outcome are redacted.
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
    except (OSError, ValueError, RecursionError):
        return None


def _unanswered(record: Mapping[str, Any]) -> int:
    """How many sends of the recorded text got no answer. A record without a valid number counts as 0."""
    count = record.get("unanswered")
    return count if type(count) is int and count > 0 else 0


def needs_resend(record: Mapping[str, Any]) -> bool:
    """True if the recorded report failed, or got no answer in fewer than three sends."""
    outcome = record.get("outcome")
    return outcome == "failed" or (outcome == "unknown" and _unanswered(record) < _MAX_UNANSWERED)


class _SendResult(NamedTuple):
    outcome: str
    error: str = ""
    refusal_code: Optional[str] = None


def _redact_notify_error(result: _SendResult, env: Mapping[str, str]) -> str:
    text = result.error
    secrets = {v for k, v in env.items() if _TOKEN_ENV_RE.match(k) and isinstance(v, str) and v}
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    line = " ".join(_redact_error_text(text).split()) or result.outcome
    # Keep the refusal code, or the end of an unstructured diagnostic.
    return line[:400] if result.refusal_code else line[-400:]


def _send_cli(argv: List[str], timeout_s: float, env: Mapping[str, str]) -> _SendResult:
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout_s, env=dict(env), check=False)
    except subprocess.TimeoutExpired:
        return _SendResult("unknown", "TimeoutExpired")
    except (OSError, ValueError) as exc:
        return _SendResult("failed", type(exc).__name__)
    stdout = proc.stdout or b""
    try:
        parsed = json.loads(stdout.decode("utf-8"))
    except (ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, dict) and parsed:
        error = parsed.get("error")
        if proc.returncode == 0 and parsed.get("ok") is not False and not error:
            return _SendResult("sent")
        if isinstance(error, dict):
            code, message = error.get("code"), error.get("message")
            if isinstance(code, str) and isinstance(message, str):
                refusal = code if proc.returncode != 0 and parsed.get("ok") is not True else None
                return _SendResult("failed", f"{code}: {message}", refusal)
    stderr = proc.stderr or b""
    detail = (stderr.strip() or stdout.strip()).decode("utf-8", "replace")
    if proc.returncode != 0:
        return _SendResult("failed", detail or f"exit_{proc.returncode}")
    if isinstance(parsed, dict) and parsed:
        return _SendResult("failed", detail or "orca_refused")
    return _SendResult("unknown", detail or "invalid_json")


def _valid_bot_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and " " not in value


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
    the same report content skips sending after ``sent`` or the third
    ``unknown`` (and may send again after ``failed`` or an earlier
    ``unknown``). Returns ``same_session``, ``no_origin``,
    ``sent``, ``failed``, or ``unknown``; never raises for a failed send and
    forwards once to the recorded bot only when Orca refuses an unknown origin.
    """
    if not isinstance(message_type, str) or message_type not in _VALID_TYPES:
        raise ValueError("message_type: unsupported value")
    if subject is not None:
        subject = _redact_error_text(_check_str(subject, "subject"))
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s: must be positive finite number")

    out, err = sys.stdout if stdout is None else stdout, sys.stderr if stderr is None else stderr
    environ = os.environ if env is None else env
    report_path = write_report(run_dir, fields)
    report_text = report_path.read_text(encoding="utf-8")
    digest = _report_digest(fields)
    record_path = report_path.parent / "notify.json"
    prior = _read_record(record_path)
    same_text = prior is not None and prior.get("report_sha256") == digest
    told = same_text and prior.get("outcome") in _DEDUP_OUTCOMES and not needs_resend(prior)
    unanswered = _unanswered(prior) if same_text else 0
    valid_origin = _valid_session_id(origin, "origin", err)
    caller = origin_from_env(environ, stderr=err)

    def _save(result: _SendResult, address: Optional[str] = None) -> None:
        payload: Dict[str, Any] = {"message_type": message_type, "origin": valid_origin, "outcome": result.outcome, "report_sha256": digest,
                                   "unanswered": unanswered + (result.outcome == "unknown")}
        if result.outcome in _ERROR_OUTCOMES:
            payload["error"] = _redact_notify_error(result, environ)
        if result.outcome == "sent" and address:
            payload["address"] = address
        try:
            _atomic_write(record_path, json.dumps(payload, sort_keys=True) + "\n")
        except OSError:
            print("failed to write notify.json", file=err)

    if valid_origin is None:
        outcome = "no_origin"
        out.write(report_text)
        if not told:
            _save(_SendResult(outcome))
        return outcome

    if valid_origin == caller:
        if resumed_by_sweep:
            if not told:
                _save(_SendResult("failed", _ORIGIN_IS_CALLER))
            return "failed"
        outcome = "same_session"
        (err if same_session_to_stderr else out).write(report_text)
        if not told:
            _save(_SendResult(outcome))
        return outcome

    if told and prior.get("origin") == valid_origin:
        return str(prior["outcome"])

    raw_cmd = environ.get("ORCA_CLI_COMMAND")
    if raw_cmd is not None and (not isinstance(raw_cmd, str) or _CTRL_RE.search(raw_cmd)):
        _save(_SendResult("failed", "invalid_orca_cli_command"))
        return "failed"
    orca_cmd = (raw_cmd or "").strip() or "orca"
    subj = subject if subject is not None else _headline(fields)

    def send(destination: str, timeout: float) -> _SendResult:
        argv = [orca_cmd, "orchestration", "send", "--to", destination, "--type", message_type,
                "--subject", subj, "--body-file", os.path.abspath(str(report_path)), "--json"]
        return _send_cli(argv, timeout, environ)

    deadline = time.monotonic() + timeout_s
    result = send(f"orca_session_id:{valid_origin}", timeout_s)
    address = None
    if result.refusal_code == "session_caller_unknown":
        note = _read_record(report_path.parent / SESSION_BOT_FILENAME)
        bot = note.get("bot") if note else None
        remaining = deadline - time.monotonic()
        if _valid_bot_id(bot) and remaining > 0:
            address = f"bot:{bot}"
            result = send(address, remaining)
    _save(result, address)
    return result.outcome
