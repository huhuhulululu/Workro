"""Stateless thin adapter for external VM lease entries (Python 3.9 stdlib only).

A leased LeaseResult is single-use for release: the first release attempt marks
that LeaseResult object consumed regardless of outcome and refuses reuse in any
adapter instance. A release that returns unknown leaves the lease for the
external entry/operator; persistence of 'release attempted' across process
restarts is the caller's ledger responsibility.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import math
import os
import selectors
import signal
import stat
import subprocess
import threading
import time
from types import MappingProxyType
from typing import Optional, Union

from .keyallow import _is_strict_command
from .policy import read_config_object, resolve_config_dir
from .schema import unique_object

DEFAULT_LONG_RUNNING_RULES = MappingProxyType({
    "min_minutes": 15,
    "kinds": frozenset({"ci_overflow", "full_suite", "build_matrix", "long_test"}),
})
MAX_ESTIMATED_MINUTES = 10080
MAX_TIMEOUT_S = 3600.0
MIN_SUITE_TIMEOUT_S = 1
MAX_SUITE_TIMEOUT_S = 600
DEFAULT_RUN_OVERHEAD_S = 60.0
DEFAULT_MAX_OUTPUT_BYTES = 65536
MAX_OUTPUT_LIMIT = 1048576
QUIET_HTTP_CODES = frozenset({401, 403, 429})
DENY_HTTP_CODES = frozenset({400, 404, 422})
KEYLESS_ENV_ALLOWLIST = ("PROVIDER_REPO", "VM_STATE", "TMPDIR", "LANG", "LC_ALL")
FORBIDDEN_LEGACY_KEY_VARS = frozenset({"WORKRO_VM_SSH_KEY", "VM_SSH_KEY"})
FORBIDDEN_ENV_ALLOWLIST_VARS = frozenset({
    "HOME", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "WORKRO_VM_SSH_KEY", "VM_SSH_KEY",
})
_VALID_STATUSES = frozenset({"leased", "denied", "cooling_down", "unknown", "released"})
_VALID_RUN_STATUSES = frozenset({"exited", "timeout", "killed", "error"})
_CONSUME_LOCK = threading.Lock()


@dataclass(frozen=True)
class LeaseResult:
    status: str
    handle: Optional[str] = None
    reason: str = ""
    http_status: Optional[int] = None
    _consumed: bool = field(default=False, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class RunResult:
    status: str
    exit_code: Optional[int] = None
    signal: Optional[Union[int, str]] = None
    timed_out: bool = False
    oom_killed: bool = False
    truncated: bool = False
    invalid_utf8: bool = False
    stdout: str = ""
    stderr: str = ""
    error: str = ""
    duration_ms: Optional[int] = None
    raw_rc: Optional[int] = None
    http_status: Optional[int] = None
    ambiguous: bool = False


def _clean_token(v, allow_dash=False):
    return (type(v) is str and bool(v) and v == v.strip() and (allow_dash or not v.startswith("-"))
            and not any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in v))


def _valid_timeout(v):
    if type(v) not in (int, float):
        return False
    try:
        val = float(v)
    except OverflowError:
        return False
    return math.isfinite(val) and 0 < val <= MAX_TIMEOUT_S


def _validate_args(args):
    if not isinstance(args, (list, tuple)) or any(type(x) is not str or "\x00" in x for x in args):
        raise ValueError("args must be a list or tuple of NUL-free strings")
    return list(args)


def is_long_running(task, rules=DEFAULT_LONG_RUNNING_RULES):
    """Classify long-running tasks via explicit rule table; unknown/invalid -> False."""
    if not isinstance(task, Mapping) or not isinstance(rules, Mapping):
        return False
    minutes = task.get("estimated_minutes")
    if minutes is not None and (type(minutes) is not int or not (0 <= minutes <= MAX_ESTIMATED_MINUTES)):
        return False
    kinds = rules.get("kinds")
    if (isinstance(kinds, (list, tuple, set, frozenset))
            and _clean_token(task.get("kind"), True) and task["kind"] in kinds):
        return True
    threshold = rules.get("min_minutes")
    return (type(threshold) is int and 1 <= threshold <= MAX_ESTIMATED_MINUTES
            and minutes is not None and minutes >= threshold)


def _validate_entry(entry):
    if not _is_strict_command(entry):
        raise ValueError("lease entry rejected by strict command validator")
    try:
        st = os.lstat(entry)
    except OSError as exc:
        raise ValueError("lease entry is missing or unreadable") from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(entry, os.X_OK):
        raise ValueError("lease entry must be a regular executable file")
    return entry


def load_lease_config(config_dir=None, env=None):
    """Load vm_lease_entry and optional vm_provider_cmd from WORKRO_CONFIG_DIR/config.json."""
    cfg = read_config_object(resolve_config_dir(config_dir=config_dir, env=env) / "config.json")
    entry = _validate_entry(cfg.get("vm_lease_entry"))
    raw_provider = cfg.get("vm_provider_cmd")
    provider_cmd = None if raw_provider is None else _validate_entry(raw_provider)
    return entry, provider_cmd


def load_lease_entry(config_dir=None, env=None):
    """Load and validate vm_lease_entry strictly from WORKRO_CONFIG_DIR/config.json."""
    return load_lease_config(config_dir=config_dir, env=env)[0]


def _has_forbidden_legacy_key_env(source_env):
    if source_env is None:
        return False
    return any(
        key in source_env and source_env.get(key) is not None
        for key in FORBIDDEN_LEGACY_KEY_VARS
    )


def _valid_suite_timeout(v):
    return type(v) is int and MIN_SUITE_TIMEOUT_S <= v <= MAX_SUITE_TIMEOUT_S


def _valid_run_overhead(v):
    if type(v) not in (int, float):
        return False
    try:
        val = float(v)
    except OverflowError:
        return False
    return math.isfinite(val) and 0.0 <= val <= MAX_TIMEOUT_S


def _prepare_run_args(args, suite_timeout):
    clean = _validate_args(args)
    expected = str(suite_timeout)
    found = False
    idx = 0
    while idx < len(clean):
        tok = clean[idx]
        if tok == "--":
            break
        if tok == "--timeout":
            if idx + 1 >= len(clean) or clean[idx + 1] != expected:
                raise ValueError("conflicting --timeout in run args")
            found = True
            idx += 2
            continue
        if tok.startswith("--timeout="):
            if tok[len("--timeout="):] != expected:
                raise ValueError("conflicting --timeout in run args")
            found = True
        idx += 1
    if not found:
        clean.extend(["--timeout", expected])
    return clean


def _build_env(source_env, allowlist):
    if (not isinstance(allowlist, (list, tuple, set, frozenset))
            or any(not _clean_token(k, True) or "=" in k for k in allowlist)):
        raise ValueError("env_allowlist must be a collection of clean variable names")
    if any(k in FORBIDDEN_ENV_ALLOWLIST_VARS for k in allowlist):
        raise ValueError("env_allowlist contains forbidden variable")
    src = os.environ if source_env is None else source_env
    raw_path = src.get("PATH") or os.environ.get("PATH") or os.defpath
    out = {"PATH": raw_path if (type(raw_path) is str and "\x00" not in raw_path) else os.defpath}
    for key in allowlist:
        if key == "PATH":
            continue
        val = src.get(key)
        if type(val) is str and "\x00" not in val:
            out[key] = val
    return out


def _reap_process_group(proc, *, reap_timeout_s=2.0):
    """SIGKILL every process in proc's process group and wait/reap before returning."""
    if os.name == "posix":
        pgid = proc.pid
        deadline = time.monotonic() + max(0.0, float(reap_timeout_s))
        while True:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                break
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                pass
            except OSError:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    else:
        try:
            proc.kill()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.wait()
        except OSError:
            pass


def _kill_process_group(proc, *, graceful_s=0.5, escalate_sig=None, reap_timeout_s=2.0):
    """Terminate a child process group cleanly (graceful signal, then SIGKILL + reap)."""
    if os.name != "posix":
        _reap_process_group(proc, reap_timeout_s=reap_timeout_s)
        return
    if graceful_s > 0:
        if escalate_sig is not None:
            term_s = min(0.1, graceful_s / 2.0)
            esc_s = max(0.0, graceful_s - term_s)
        else:
            term_s = graceful_s
            esc_s = 0.0
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            if proc.poll() is None:
                try:
                    proc.wait()
                except OSError:
                    pass
            return
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=term_s)
            except subprocess.TimeoutExpired:
                pass
        if escalate_sig is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, escalate_sig)
            except ProcessLookupError:
                if proc.poll() is None:
                    try:
                        proc.wait()
                    except OSError:
                        pass
                return
            except OSError:
                pass
            if esc_s > 0 and proc.poll() is None:
                try:
                    proc.wait(timeout=esc_s)
                except subprocess.TimeoutExpired:
                    pass
    _reap_process_group(proc, reap_timeout_s=reap_timeout_s)


def _wait_process_group_exit(pgid, deadline, argv, timeout):
    """Wait until no processes remain in pgid; raise TimeoutExpired if deadline elapses."""
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        except OSError:
            return
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        time.sleep(min(0.01, rem))


def _run_proc_capped(
    argv, timeout, env, max_stdout_bytes, *,
    capture_stderr=False, max_stderr_bytes=65536, on_spawn=None,
    graceful_kill_s=0.5, escalate_sig=None, cwd=None,
):
    """Run argv in its own process group/session with monotonic timeout, capped output, and full group reap."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    stderr_target = subprocess.PIPE if capture_stderr else subprocess.DEVNULL
    use_new_session = os.name == "posix"
    eff_escalate = (
        getattr(signal, "SIGUSR1", None)
        if (escalate_sig is None and graceful_kill_s > 0 and use_new_session)
        else escalate_sig
    )
    try:
        proc = subprocess.Popen(
            list(argv), shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=stderr_target, env=env,
            cwd=cwd, start_new_session=use_new_session,
        )
    except OSError:
        return None, None, b"", "spawn_failed"
    out_chunks, err_chunks = [], []
    out_total, err_total = 0, 0
    try:
        if on_spawn is not None:
            on_spawn(proc)
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            active_fds = 1
            if capture_stderr and proc.stderr is not None:
                sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")
                active_fds += 1
            while active_fds > 0:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                events = sel.select(rem)
                if not events:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in events:
                    fd = key.fileobj.fileno()
                    if key.data == "stdout":
                        data = os.read(fd, min(4096, max_stdout_bytes - out_total + 1))
                        if not data:
                            active_fds -= 1
                            if capture_stderr:
                                sel.unregister(key.fileobj)
                            continue
                        out_total += len(data)
                        if out_total > max_stdout_bytes:
                            _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
                            return None, None, b"".join(err_chunks), "output_overflow"
                        out_chunks.append(data)
                    else:
                        data = os.read(fd, 4096)
                        if not data:
                            active_fds -= 1
                            sel.unregister(key.fileobj)
                            continue
                        if err_total < max_stderr_bytes:
                            keep = data[: max_stderr_bytes - err_total]
                            err_chunks.append(keep)
                            err_total += len(keep)
        rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        if use_new_session:
            _wait_process_group_exit(proc.pid, deadline, argv, timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
        return None, None, b"".join(err_chunks), "outer_timeout"
    except OSError:
        _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
        return None, None, b"".join(err_chunks), "exec_failed"
    except BaseException:
        try:
            _kill_process_group(proc, graceful_s=graceful_kill_s, escalate_sig=eff_escalate)
        except BaseException:
            _reap_process_group(proc)
        raise
    finally:
        if on_spawn is not None:
            on_spawn(None)
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
    return rc, b"".join(out_chunks), b"".join(err_chunks), None


def _run_capped_detail(argv, timeout, env, max_bytes):
    rc, raw, _, fail_reason = _run_proc_capped(argv, timeout, env, max_bytes)
    return rc, raw, fail_reason


def _run_capped(argv, timeout, env, max_bytes):
    rc, raw, _ = _run_capped_detail(argv, timeout, env, max_bytes)
    return rc, raw


def _decode_json_object(raw, *, allow_empty=False):
    """Strictly decode UTF-8 bytes into a single duplicate-key-free JSON object."""
    try:
        text = raw.decode("utf-8", errors="strict").strip()
        if not text:
            return {} if allow_empty else None
        doc = json.loads(text, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return doc if type(doc) is dict else None


def _parse_output(raw):
    doc = _decode_json_object(raw, allow_empty=True)
    if (doc is None
            or ("ambiguous" in doc and type(doc["ambiguous"]) is not bool)
            or (doc.get("http_status") is not None and type(doc["http_status"]) is not int)
            or (doc.get("status") is not None
                and (type(doc["status"]) is not str or doc["status"] not in _VALID_STATUSES))
            or (doc.get("handle") is not None and not _clean_token(doc["handle"]))
            or (doc.get("reason") is not None and type(doc["reason"]) is not str)):
        return None
    return doc


def _validate_run_output(doc):
    if type(doc) is not dict:
        return None
    status = doc.get("status")
    if type(status) is not str or status not in _VALID_RUN_STATUSES:
        return None
    sig = doc.get("signal")
    if sig is not None and not (type(sig) is int or (type(sig) is str and bool(sig) and sig == sig.strip())):
        return None
    if any(doc.get(k) is not None and type(doc.get(k)) is not int for k in ("exit_code", "raw_rc", "http_status")):
        return None
    if doc.get("duration_ms") is not None and (type(doc["duration_ms"]) is not int or doc["duration_ms"] < 0):
        return None
    if doc.get("v") is not None and (type(doc["v"]) is not int or doc["v"] < 1):
        return None
    if any(doc.get(k) is not None and type(doc.get(k)) is not bool
           for k in ("timed_out", "oom_killed", "truncated", "invalid_utf8", "ambiguous")):
        return None
    if any(doc.get(k) is not None and type(doc.get(k)) is not str for k in ("stdout", "stderr", "error", "reason")):
        return None
    return doc


def _parse_run_output(raw):
    return _validate_run_output(_decode_json_object(raw, allow_empty=False))


def _map_run_result(rc, doc, *, fail_reason=None):
    if rc is None:
        err = fail_reason or "run_failed"
        return RunResult(
            status="error", timed_out=(err == "outer_timeout"),
            truncated=(err == "output_overflow"), error=err, ambiguous=True,
        )
    if rc not in (0, 2, 3, 4):
        code = doc.get("http_status") if isinstance(doc, dict) else None
        return RunResult(status="error", error=f"unexpected_rc_{rc}", raw_rc=rc, http_status=code, ambiguous=True)
    if doc is None:
        return RunResult(status="error", error="malformed_run_output", raw_rc=rc, ambiguous=True)

    st = doc["status"]
    timed_out_raw = doc.get("timed_out")
    base = {
        "exit_code": doc.get("exit_code"),
        "signal": doc.get("signal"),
        "timed_out": timed_out_raw if timed_out_raw is not None else (st == "timeout"),
        "oom_killed": bool(doc.get("oom_killed", False)),
        "truncated": bool(doc.get("truncated", False)),
        "invalid_utf8": bool(doc.get("invalid_utf8", False)),
        "stdout": doc.get("stdout") or "",
        "stderr": doc.get("stderr") or "",
        "error": doc.get("error") or doc.get("reason") or "",
        "duration_ms": doc.get("duration_ms"),
        "raw_rc": doc.get("raw_rc") if doc.get("raw_rc") is not None else rc,
        "http_status": doc.get("http_status"),
        "ambiguous": bool(doc.get("ambiguous", False)),
    }

    def _build(status, **overrides):
        return RunResult(status=status, **{**base, **overrides})

    if base["ambiguous"]:
        return _build("error", error=base["error"] or "ambiguous_run_result", ambiguous=True)
    if rc in (2, 3, 4):
        contradictory = st != "error"
        default_err = f"contradictory_run_rc_{rc}" if contradictory else f"run_rc_{rc}"
        return _build("error", error=base["error"] or default_err, ambiguous=contradictory)

    # rc == 0 and not ambiguous
    bad_http = base["http_status"] not in (None, 200)
    if st == "exited":
        if base["exit_code"] is None or base["timed_out"] or base["oom_killed"] or base["error"] or bad_http:
            return _build("error", error=base["error"] or "contradictory_exited_result", ambiguous=True)
        return _build("exited", timed_out=False, oom_killed=False, error="", ambiguous=False)
    if st == "timeout":
        if timed_out_raw is False or bad_http:
            return _build("error", error=base["error"] or "contradictory_timeout_result", ambiguous=True)
        return _build("timeout", timed_out=True, ambiguous=False)
    if st == "killed":
        if bad_http:
            return _build("error", error=base["error"] or "contradictory_killed_result", ambiguous=True)
        return _build("killed", ambiguous=False)
    return _build("error", error=base["error"] or "run_error", ambiguous=False)


def _map_result(mode, rc, doc, handle=None):
    if rc is None or doc is None or rc not in (0, 2, 3, 4) or doc.get("ambiguous"):
        code = doc.get("http_status") if isinstance(doc, dict) else None
        return LeaseResult("unknown", handle=handle, reason="unknown", http_status=code)
    st, code, reason = doc.get("status"), doc.get("http_status"), doc.get("reason") or ""
    body_h = doc.get("handle")
    if mode == "release" and body_h is not None and body_h != handle:
        return LeaseResult("unknown", handle=handle, reason="handle_mismatch", http_status=code)
    if mode == "acquire" and rc == 0 and st in (None, "leased") and code in (None, 200, 201, 202) and body_h:
        return LeaseResult("leased", handle=body_h, reason=reason, http_status=code)
    if mode == "release" and rc == 0 and st in (None, "released") and code in (None, 200, 202, 204, 404):
        return LeaseResult("released", handle=handle, reason=reason, http_status=code)
    if (mode == "release" or body_h is None) and (
        (rc == 3 and st in (None, "cooling_down") and code in (None, 401, 403, 429))
        or (rc == 4 and code in QUIET_HTTP_CODES and st in (None, "cooling_down", "denied"))
    ):
        return LeaseResult("cooling_down", handle=handle, reason=reason or "cooling_down", http_status=code)
    if (mode == "release" or body_h is None) and st in (None, "denied") and (
        (rc == 2 and code is None) or (rc == 4 and (code is None or code in DENY_HTTP_CODES))
    ):
        return LeaseResult("denied", handle=handle, reason=reason or f"{mode}_denied", http_status=code)
    return LeaseResult("unknown", handle=handle, reason=reason or f"contradictory_{mode}", http_status=code)


class VMLeaseAdapter:
    """Thin wrapper over an external VM lease entry loaded strictly from operator config."""

    def __init__(self, *, config_dir=None, env=None, timeout=30.0, env_allowlist=(),
                 max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES):
        if not _valid_timeout(timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        if type(max_output_bytes) is not int or not (1 <= max_output_bytes <= MAX_OUTPUT_LIMIT):
            raise ValueError("max_output_bytes must be an int in [1, 1048576]")
        self._env_is_implicit = env is None
        src_env = os.environ if env is None else env
        self._legacy_ssh_key_present = _has_forbidden_legacy_key_env(src_env)
        self.entry, self.provider_cmd = load_lease_config(config_dir=config_dir, env=env)
        self.timeout = float(timeout)
        self.max_output_bytes = max_output_bytes
        self._child_env = _build_env(env, env_allowlist)
        if self.provider_cmd is not None:
            self._child_env["PROVIDER_CMD"] = self.provider_cmd

    def _has_legacy_ssh_key(self):
        return self._legacy_ssh_key_present or (
            self._env_is_implicit and _has_forbidden_legacy_key_env(os.environ)
        )

    def _validated_entry(self):
        entry = _validate_entry(self.entry)
        if self.provider_cmd is not None:
            _validate_entry(self.provider_cmd)
        return entry

    def _exec(self, cmd, args):
        argv = [self._validated_entry(), cmd] + _validate_args(args)
        rc, raw = _run_capped(argv, self.timeout, self._child_env, self.max_output_bytes)
        return rc, (None if raw is None else _parse_output(raw))

    def acquire(self, args=()):
        """Statelessly call external acquire and map to leased/denied/cooling_down/unknown."""
        if self._has_legacy_ssh_key():
            return LeaseResult("denied", reason="legacy_ssh_key_forbidden")
        return _map_result("acquire", *self._exec("acquire", args))

    def run(self, lease, args=(), *, suite_timeout, run_overhead_s=DEFAULT_RUN_OVERHEAD_S,
            max_output_bytes=MAX_OUTPUT_LIMIT):
        """Run a test suite on an unconsumed leased handle with dedicated timeout/output budgets."""
        if type(lease) is not LeaseResult:
            raise ValueError("run requires a LeaseResult")
        if self._has_legacy_ssh_key():
            return RunResult(status="error", error="legacy_ssh_key_forbidden")
        if not _valid_suite_timeout(suite_timeout):
            raise ValueError("suite_timeout must be an int in [1, 600]")
        if not _valid_run_overhead(run_overhead_s):
            raise ValueError("run_overhead_s must be a finite number in [0, 3600]")
        if type(max_output_bytes) is not int or not (1 <= max_output_bytes <= MAX_OUTPUT_LIMIT):
            raise ValueError("max_output_bytes must be an int in [1, 1048576]")
        if lease.status != "leased":
            return RunResult(status="error", error="not_definitively_leased")
        if not _clean_token(lease.handle):
            raise ValueError("leased handle must be a clean non-empty token")
        with _CONSUME_LOCK:
            if lease._consumed:
                return RunResult(status="error", error="lease_already_consumed")
        run_args = _prepare_run_args(args, suite_timeout)
        outer_timeout = min(MAX_TIMEOUT_S, float(suite_timeout) + float(run_overhead_s))
        argv = [self._validated_entry(), "run", lease.handle] + run_args
        rc, raw, fail_reason = _run_capped_detail(argv, outer_timeout, self._child_env, max_output_bytes)
        doc = None if raw is None else _parse_run_output(raw)
        return _map_run_result(rc, doc, fail_reason=fail_reason)

    def release(self, lease, args=()):
        """Send release once for a fresh leased LeaseResult; refuse reuse in any adapter."""
        if type(lease) is not LeaseResult:
            raise ValueError("release requires a LeaseResult")
        if lease.status != "leased":
            return LeaseResult("unknown", handle=lease.handle if _clean_token(lease.handle) else None,
                               reason="not_definitively_leased")
        if not _clean_token(lease.handle):
            raise ValueError("leased handle must be a clean non-empty token")
        clean_args = _validate_args(args)
        with _CONSUME_LOCK:
            if lease._consumed:
                return LeaseResult("unknown", handle=lease.handle, reason="lease_already_consumed")
            object.__setattr__(lease, "_consumed", True)
        return _map_result("release", *self._exec("release", [lease.handle] + clean_args), handle=lease.handle)
