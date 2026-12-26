from __future__ import annotations
from dataclasses import dataclass
import json, os, signal, stat, subprocess, time
from typing import Any, Dict, List, Mapping, Optional, Sequence
from .keyallow import _is_strict_command
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .schema import unique_object

_MAX_BYTES = 1_048_576
_TERM_GRACE_S = 4.9  # Reserve 100 ms of the five seconds for wakeup, the last probe and SIGKILL.
_STOP, _RETRY = frozenset({3, 7, 8}), frozenset({4, 5, 22})
_PASS = frozenset({"approve", "approved"})
_STOP_R = {3: "review_already_reviewed", 7: "review_scope_drift", 8: "review_round_cap"}
_RETRY_R = {4: "review_no_valid_verdict", 5: "review_model_unconfirmed", 22: "review_environment"}
@dataclass(frozen=True)
class ReviewRunResult:
    status: str; exit_code: Optional[int]; reason: str; go: bool; retryable: bool; verdict_path: Optional[str] = None

def _load_cfg(config_dir=None, env=None):
    try: raw = read_config_object(resolve_config_dir(config_dir=config_dir, env=env) / "local-exec.json")
    except ConfigFileError: raise ValueError("missing_review_config")
    e = raw.get("entries")
    if not isinstance(e, Mapping): raise ValueError("missing_review_config")
    s, r = e.get("review_script"), e.get("review_reviewer")
    if type(s) is not str or not s.strip(): raise ValueError("missing_review_script")
    if not (type(r) is str and r and r == r.strip() and " " not in r and "\t" not in r and all(33 <= ord(c) < 127 for c in r)):
        raise ValueError("missing_review_reviewer")
    path = s.strip()
    if not _is_strict_command(path): raise ValueError("missing_review_script")
    try: st = os.lstat(path)
    except OSError: raise ValueError("missing_review_script")
    if not stat.S_ISREG(st.st_mode) or not os.access(path, os.X_OK): raise ValueError("missing_review_script")
    return path, r

def script_lane_prefix(lane_entry: str, *, config_dir=None, env=None) -> List[str]:
    script = _load_cfg(config_dir, env)[0]
    tokens = lane_entry.split()
    if not tokens or tokens[0] != script: raise ValueError("entry_binding_mismatch")
    return tokens

def _signal_group(pgid: int, sig: int) -> bool:
    try: os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError): return False  # gone, or only zombies left (EPERM on some systems)
    return True

def _end_group(proc: subprocess.Popen) -> None:
    """SIGTERM the script's group, SIGKILL what outlives the grace period, reap the script."""
    alive = True
    try:
        deadline = time.monotonic() + _TERM_GRACE_S
        alive = _signal_group(proc.pid, signal.SIGTERM)
        while alive:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.02, remaining))
            proc.poll()  # reap the script, or its zombie keeps the group in existence
            alive = _signal_group(proc.pid, 0)
    finally:  # a second interrupt during the grace period must not leave the group alive
        if alive: _signal_group(proc.pid, signal.SIGKILL)
        proc.wait()

def run_review(*, base, cwd, findings_file, verdict_file, repo, tip, diff_sha256, config_dir=None, env=None,
               focus=None, rereview=None, runner=None, timeout=3600.0, cmd_prefix=None) -> ReviewRunResult:
    try: script, reviewer = _load_cfg(config_dir, env)
    except ValueError as exc: return ReviewRunResult("refused", None, str(exc), False, False)
    prefix = list(cmd_prefix) if cmd_prefix is not None else [script, "review"]
    if not prefix or prefix[0] != script: return ReviewRunResult("refused", None, "entry_binding_mismatch", False, False)
    os.makedirs(os.path.dirname(findings_file), mode=0o700, exist_ok=True)
    argv = prefix + ["--base", base, "--cwd", cwd, "--findings-file", findings_file, "--reviewer", reviewer]
    if focus: argv += ["--focus", focus]
    if rereview: argv += ["--rereview", rereview]
    if runner is None:
        try:
            proc = subprocess.Popen(list(argv), cwd=cwd, env=(dict(env) if env is not None else None),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, shell=False, start_new_session=True)
            try: rc, err = proc.wait(timeout=timeout), None
            except BaseException: _end_group(proc); raise
        except subprocess.TimeoutExpired: rc, err = None, "timeout"
        except OSError: rc, err = None, "review_exec_failed"
    else:
        from .exec_local import _scrubbed_worker_env
        run_env = dict(env) if env is not None else _scrubbed_worker_env()
        try:
            try: raw = runner(list(argv), cwd=cwd, env=run_env, timeout=timeout)
            except TypeError: raw = runner(list(argv), cwd=cwd, env=run_env)
        except subprocess.TimeoutExpired: return ReviewRunResult("failed", 1, "review_timeout", False, True)
        except Exception: return ReviewRunResult("failed", 1, "review_exec_failed", False, True)
        rc = raw[0] if isinstance(raw, tuple) else raw if isinstance(raw, int) else getattr(raw, "returncode", None)
        err = None if isinstance(rc, int) else "review_exec_failed"
    if err == "timeout": return ReviewRunResult("failed", 1, "review_timeout", False, True)
    if rc is None: return ReviewRunResult("failed", 1, err or "review_exec_failed", False, True)
    if rc in _STOP: return ReviewRunResult("failed", rc, _STOP_R[rc], False, False)
    if rc in _RETRY: return ReviewRunResult("failed", rc, _RETRY_R[rc], False, True)
    if rc != 0: return ReviewRunResult("failed", rc if rc != 2 else rc, "review_usage" if rc == 2 else f"review_exit_{rc}", False, rc != 2)
    try:
        with open(findings_file, "rb") as fh: blob = fh.read(_MAX_BYTES + 1)
        if not blob or len(blob) > _MAX_BYTES: return ReviewRunResult("failed", 1, "review_findings_invalid", False, True)
        doc = json.loads(blob.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(doc, dict): return ReviewRunResult("failed", 1, "review_findings_invalid", False, True)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError): return ReviewRunResult("failed", 1, "review_findings_unreadable", False, True)
    v = doc.get("verdict")
    go = v in _PASS or (v == "needs-attention" and isinstance(doc.get("findings"), list)
                        and all(not (isinstance(i, Mapping) and i.get("severity") in ("high", "critical")) for i in doc["findings"]))
    payload = (json.dumps({"repo": repo, "base": base, "tip": tip, "diff_sha256": diff_sha256,
                           "verdict": "approve" if go else "reject"}, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
    try:
        os.makedirs(os.path.dirname(verdict_file), mode=0o700, exist_ok=True)
        tmp = f"{verdict_file}.tmp.{os.getpid()}.{time.time_ns()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try: os.write(fd, payload); os.fsync(fd)
        finally: os.close(fd)
        os.replace(tmp, verdict_file)
    except OSError: return ReviewRunResult("failed", 1, "review_verdict_write_failed", False, True)
    return ReviewRunResult("completed", 0, "review_go" if go else "review_no_go", go, False, verdict_file)