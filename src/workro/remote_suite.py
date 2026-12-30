"""Run the pre-merge full test suite via an operator-configured remote entry."""
from __future__ import annotations

import contextlib, os, selectors, shutil, signal, stat, subprocess, tempfile, time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple, Union
from uuid import uuid4
from . import accept, exec_local, policy, remote_adapter

SUITE_CMD = "PYTHONPATH=src python3 -m unittest discover -s tests"
DEFAULT_TIMEOUT_S, DEFAULT_LOG_LIMIT_BYTES = 600.0, 65536
_SYS_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
_ALLOWED_KEYS = frozenset({"script", "timeout_s", "log_limit_bytes", "suite_cmd", "suite_cmd_by_repo"})
MAX_TIMEOUT_S = 86400.0
MAX_SUITE_CMD_LEN = 1024


def _checked_timeout(value: Any) -> Optional[float]:
    """Return ``value`` as a bounded float via ``remote_adapter.validate_timeout``, else None."""
    try: return remote_adapter.validate_timeout(value, max_timeout_s=MAX_TIMEOUT_S)
    except ValueError: return None


def _validate_suite_cmd(raw: Any) -> Optional[str]:
    """Validate a single-line operator-configured suite command string; None on invalid/secret input."""
    if type(raw) is not str or not raw or raw != raw.strip() or len(raw) > MAX_SUITE_CMD_LEN:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    if exec_local._contains_secret_shape(raw):
        return None
    return raw


def _validate_repo_key(raw: Any) -> Optional[str]:
    if type(raw) is not str or not raw or raw != raw.strip() or ".." in raw:
        return None
    if not exec_local._REPO_KEY_RE.fullmatch(raw) or exec_local._contains_secret_shape(raw):
        return None
    return raw


def _bound_log(raw: Union[bytes, str], limit: int) -> str:
    data = raw if isinstance(raw, bytes) else raw.encode("utf-8", "replace")
    return data[:limit].decode("utf-8", "ignore") if len(data) > limit else data.decode("utf-8", "replace")


def _kill_pgrp(proc: subprocess.Popen) -> None:
    try: os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError: pass
    except PermissionError:
        with contextlib.suppress(OSError): proc.kill()
    with contextlib.suppress(OSError): proc.wait(timeout=5.0)
def _load_suite_config(config_dir: Optional[Union[str, Path]]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cfg_path = policy.resolve_config_dir(config_dir) / "local-exec.json"
    try: doc = exec_local._read_regular_json(cfg_path, missing_code="missing_exec_config", invalid_code="invalid_exec_config")
    except exec_local.ExecLocalError as exc:
        return None, ("suite_config_missing" if exc.code == "missing_exec_config" else "suite_entry_invalid")
    rs = doc.get("remote_suite")
    if rs is None: return None, "suite_config_missing"
    if type(rs) is not dict or not set(rs).issubset(_ALLOWED_KEYS): return None, "suite_entry_invalid"
    try: script = remote_adapter.validate_entry_path(rs.get("script"))
    except ValueError: return None, "suite_entry_invalid"
    syms = accept._symlink_ancestors(script) if not exec_local._contains_secret_shape(script) else None
    if syms is None or any(s not in _SYS_SYMLINKS or os.path.realpath(s) != f"/private{s}" for s in syms):
        return None, "suite_entry_invalid"
    try: st = os.lstat(script)
    except OSError: return None, "suite_entry_invalid"
    if not stat.S_ISREG(st.st_mode) or not (st.st_mode & 0o111) or not os.access(script, os.X_OK):
        return None, "suite_entry_invalid"
    raw_t = rs["timeout_s"] if "timeout_s" in rs else DEFAULT_TIMEOUT_S
    raw_l = rs["log_limit_bytes"] if "log_limit_bytes" in rs else DEFAULT_LOG_LIMIT_BYTES
    timeout = _checked_timeout(raw_t)
    if timeout is None or type(raw_l) is not int or raw_l <= 0: return None, "suite_entry_invalid"
    if "suite_cmd" in rs:
        default_cmd = _validate_suite_cmd(rs["suite_cmd"])
        if default_cmd is None: return None, "suite_entry_invalid"
    else:
        default_cmd = SUITE_CMD
    by_repo: Dict[str, str] = {}
    if "suite_cmd_by_repo" in rs:
        raw_map = rs["suite_cmd_by_repo"]
        if type(raw_map) is not dict: return None, "suite_entry_invalid"
        for repo_key, cmd_val in raw_map.items():
            clean_repo = _validate_repo_key(repo_key)
            clean_cmd = _validate_suite_cmd(cmd_val)
            if clean_repo is None or clean_cmd is None:
                return None, "suite_entry_invalid"
            by_repo[clean_repo] = clean_cmd
    repos_map: Dict[str, str] = {}
    raw_repos = doc.get("repos")
    if type(raw_repos) is dict:
        for repo_key, path_val in raw_repos.items():
            if (
                _validate_repo_key(repo_key) is not None
                and type(path_val) is str
                and path_val
                and path_val == path_val.strip()
                and "\x00" not in path_val
                and os.path.isabs(path_val)
            ):
                repos_map[repo_key] = path_val
    return {
        "script": script,
        "timeout_s": timeout,
        "log_limit_bytes": raw_l,
        "suite_cmd": default_cmd,
        "suite_cmd_by_repo": by_repo,
        "repos": repos_map,
    }, None


def resolve_suite_cmd(
    cfg: Mapping[str, Any],
    *,
    repo: Optional[str] = None,
    repo_path: Optional[Union[str, Path]] = None,
    suite_cmd: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve effective suite command: explicit suite_cmd > repo override > config default > SUITE_CMD."""
    if suite_cmd is not None:
        clean_cmd = _validate_suite_cmd(suite_cmd)
        if clean_cmd is None:
            return None, "suite_entry_invalid"
        return clean_cmd, None
    by_repo = cfg.get("suite_cmd_by_repo") or {}
    if repo is not None:
        clean_repo = _validate_repo_key(repo)
        if clean_repo is None:
            return None, "suite_entry_invalid"
        if clean_repo in by_repo:
            return by_repo[clean_repo], None
    elif by_repo and repo_path is not None:
        repo_real = os.path.realpath(str(repo_path))
        matched_cmds = []
        for repo_key, configured_path in (cfg.get("repos") or {}).items():
            if repo_key not in by_repo:
                continue
            try:
                if os.path.realpath(configured_path) == repo_real:
                    cmd = by_repo[repo_key]
                    if cmd not in matched_cmds:
                        matched_cmds.append(cmd)
            except OSError:
                continue
        if len(matched_cmds) > 1:
            return None, "suite_entry_invalid"
        if len(matched_cmds) == 1:
            return matched_cmds[0], None
    return cfg.get("suite_cmd", SUITE_CMD), None


def _exec_cmd(
    argv: Sequence[str], cwd: str, env: Mapping[str, str], timeout: float, log_limit: int, runner: Any
) -> Tuple[Optional[int], str, bool, Optional[str]]:
    if runner is not None:
        try: raw = runner(list(argv), cwd=cwd, env=dict(env), timeout=timeout)
        except subprocess.TimeoutExpired as exc: return None, _bound_log(exc.output or b"", log_limit), True, None
        except Exception: return None, "", False, "exec_error"
        if hasattr(raw, "returncode"): rc, out, err = raw.returncode, raw.stdout, raw.stderr
        elif isinstance(raw, tuple) and len(raw) in (2, 3): rc, out, err = raw[0], raw[1], (raw[2] if len(raw) == 3 else "")
        else: return None, "", False, "exec_error"
        if type(rc) is not int: return None, "", False, "exec_error"
        parts = [p.encode("utf-8", "replace") if isinstance(p, str) else p for p in (out or "", err or "") if isinstance(p, (str, bytes))]
        return rc, _bound_log(b"".join(parts), log_limit), False, None
    try:
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=cwd, env=dict(env), shell=False, start_new_session=True)
    except OSError: return None, "", False, "exec_error"
    assert proc.stdout is not None
    deadline, buf, timed_out, sel = time.monotonic() + timeout, bytearray(), False, selectors.DefaultSelector()
    try:
        sel.register(proc.stdout, selectors.EVENT_READ)
        fd = proc.stdout.fileno()
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0 or not sel.select(rem): timed_out = True; break
            chunk = os.read(fd, 8192)
            if not chunk: break
            if len(buf) < log_limit: buf.extend(chunk[: log_limit - len(buf)])
        if not timed_out:
            try: rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired: timed_out = True
        if timed_out: _kill_pgrp(proc); return None, _bound_log(bytes(buf), log_limit), True, None
        return rc, _bound_log(bytes(buf), log_limit), False, None
    except BaseException: _kill_pgrp(proc); raise
    finally:
        sel.close(); proc.stdout.close()
        if proc.poll() is None: _kill_pgrp(proc)
def run_remote_suite(
    tree_sha: str, *, repo_path: Union[str, Path], config_dir: Optional[Union[str, Path]] = None,
    runner: Any = None, timeout_s: Optional[float] = None,
    on_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
    repo: Optional[str] = None,
    suite_cmd: Optional[str] = None,
) -> Tuple[str, Optional[int], str, str]:
    """Run the suite on an archived tree and report each executed entry at completion."""
    cfg, cfg_err = _load_suite_config(config_dir)
    if cfg_err or cfg is None: return "refused", None, "", cfg_err or "suite_entry_invalid"
    eff_t = cfg["timeout_s"] if timeout_s is None else _checked_timeout(timeout_s)
    if eff_t is None: return "refused", None, "", "suite_entry_invalid"
    if suite_cmd is not None and _validate_suite_cmd(suite_cmd) is None:
        return "refused", None, "", "suite_entry_invalid"
    if repo is not None and _validate_repo_key(repo) is None:
        return "refused", None, "", "suite_entry_invalid"
    sha = accept._normalize_git_sha(tree_sha)
    if not sha or not sha.strip("0") or not isinstance(repo_path, (str, Path)) or not str(repo_path) or "\x00" in str(repo_path):
        return "failed", None, "", "suite_entry_failed"
    repo_real = os.path.realpath(str(repo_path))
    if not os.path.isdir(repo_real): return "failed", None, "", "suite_entry_failed"
    eff_cmd, cmd_err = resolve_suite_cmd(cfg, repo=repo, repo_path=repo_real, suite_cmd=suite_cmd)
    if cmd_err or eff_cmd is None:
        return "refused", None, "", cmd_err or "suite_entry_invalid"
    scratch = os.path.realpath(tempfile.mkdtemp(prefix="workro-rsuite-"))
    try:
        os.chmod(scratch, 0o700)
        if repo_real == os.sep or scratch == repo_real or scratch.startswith(repo_real + os.sep): return "failed", None, "", "suite_entry_failed"
        env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": scratch, "LANG": os.environ.get("LANG") or "C", "TMPDIR": scratch}
        if any("\x00" in v for v in env.values()): return "failed", None, "", "suite_entry_failed"
        tarball, limit = os.path.join(scratch, "tree.tar"), cfg["log_limit_bytes"]
        g_rc, g_out, g_to, g_err = _exec_cmd(["git", "-C", repo_real, "archive", "--format=tar", "--output", tarball, sha], scratch, {**env, **accept._GIT_ISOLATION_ENV}, eff_t, limit, runner)
        if g_to or g_err or g_rc != 0 or (runner is None and not os.path.isfile(tarball)):
            return "failed", None, g_out, "suite_entry_failed"
        started_at = time.time()
        rc, out, timed_out, err = _exec_cmd([cfg["script"], "--tarball", tarball, "--suite-cmd", eff_cmd], scratch, env, eff_t, limit, runner)
        completed_at = time.time()
        if err or (rc is None and not timed_out):
            return "failed", None, out, "suite_entry_failed"
        if timed_out:
            status, reason = "timeout", "suite_timeout"
        elif rc == 0:
            status, reason = "passed", "suite_passed"
        else:
            status, reason = "failed", "suite_failed"
        if on_complete is not None:
            on_complete({
                "run_id": f"remote-suite-{uuid4().hex}",
                "tree_sha": sha,
                "status": status,
                "started_at": started_at,
                "completed_at": completed_at,
            })
        return status, rc, out, reason
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
