"""Subprocess, probe, process-scan, and remote-load collectors for Workro readings (Python 3.9 stdlib only).

Handles capacity-script resolution/execution, Orca active-worker pagination,
ps-based external process counting, Claude/Orca OAuth probe invocation, and
SSH remote-load sampling with atomic O_NOFOLLOW/fsync caching via sys_io.
"""

from __future__ import annotations

from . import sys_io
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .readings_parse import (
    REMOTE_LOAD_HOST,
    _clean_limit_text,
    _finite_remote_load_number,
    _force_unknown,
    _iso_utc,
    _merge_probed_accounts,
    _now_utc,
    _orca_oauth_probe_meta,
    _parse_capacity_summary_with_meta,
    _parse_claude_usage_probe,
    _parse_iso,
    _parse_orca_oauth_accounts,
    parse_loadavg,
)
import hashlib
import json
import math
import os
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

DEFAULT_CAPACITY_TIMEOUT_S = 65
DEFAULT_CLAUDE_USAGE_TIMEOUT_S = 30.0
MAX_CLAUDE_USAGE_TIMEOUT_S = 30.0
DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES = 256 * 1024
DEFAULT_ORCA_TIMEOUT_S = 30
DEFAULT_PS_TIMEOUT_S = 15
MAX_ORCA_PAGES = 10
_CLAUDE_PROBE_ENV_KEYS = ("PATH", "HOME", "USER", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")

_TERMINAL_WORKER_STATES = frozenset({
    "succeeded", "failed", "stopped", "abandoned", "canceled", "cancelled", "closed",
    "done", "completed", "exited", "finished", "timeout", "timed_out",
})

REMOTE_LOAD_CACHE_S = 30
REMOTE_LOAD_TIMEOUT_S = 15
REMOTE_LOAD_CACHE_FILE = "remote-load-cache.json"
_REMOTE_LOAD_COMMAND = "cat /proc/loadavg"

# External process matching rules aligned with workflow scripts/cloud/local-run.sh (OPS-18).
_DIRECT_TARGETS = frozenset({"cursor-agent", "grok", "agy"})
_SHELL_INTERPS = frozenset({"sh", "bash", "zsh", "dash"})
_JS_INTERPS = frozenset({"node", "nodejs", "bun", "deno"})
_PY_INTERPS = frozenset({"python", "python3"})
_PERSISTENT_ACP_SUBCMDS = {
    "agy": ("acp",),
    "cursor-agent": ("acp",),
    "grok": ("agent",),
}
_CLI_TASK_FLAGS = {
    "agy": frozenset({"-p", "--print", "--prompt", "-i", "--prompt-interactive"}),
    "cursor-agent": frozenset({"-p", "--print"}),
}
_CLI_VALUE_FLAGS = {
    "agy": frozenset({
        "--add-dir", "--agent", "--conversation", "--effort", "--input-format", "--json-schema",
        "--log-file", "--mode", "--model", "--output-format", "--print-timeout", "--project", "--settings", "-r",
    }),
    "cursor-agent": frozenset({
        "--api-key", "-H", "--header", "-e", "--endpoint", "--output-format", "--mode", "--model",
        "--sandbox", "--workspace", "--add-dir", "--plugin-dir", "-w", "--worktree", "--worktree-base", "--resume",
    }),
}
_GLOBAL_TASK_MARKER_TOKENS = frozenset({
    "-p", "--print", "--prompt", "--prompt-interactive", "--prompt-file", "--message",
})
_GLOBAL_TASK_MARKER_PREFIXES = ("--prompt=", "--print=", "--message=")
_INTERP_SKIP = {
    "env": (("-S", "--split-string"), ("-u", "--unset", "-C", "--chdir"), "", True),
    "shell": (("-c", "-s", "--command"), ("-o", "+o"), "cs", False),
    "js": (("-e", "--eval", "-p", "--print", "eval", "repl"), ("-r", "--require", "--import", "--loader"), "", False),
    "py": (("-c", "-m"), (), "cm", False),
}

RunCmdFn = Callable[[Sequence[str], Optional[float], Optional[Dict[str, str]]], Tuple[int, str]]

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _readings_attr(name: str, default: Any) -> Any:
    """Resolve an attribute via workro.readings when patched there, preserving monkeypatch parity."""
    mod = sys.modules.get("workro.readings")
    if mod is None:
        return default
    val = getattr(mod, name, _MISSING)
    if val is _MISSING:
        return default
    orig = _ORIG_ATTRS.get(name, _MISSING)
    if orig is _MISSING or val is not orig:
        return val
    return default


def _env_capacity_script(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    src = os.environ if env is None else env
    raw = src.get("WORKRO_CAPACITY_SCRIPT")
    cleaned = raw.strip() if isinstance(raw, str) else ""
    return cleaned or None


def _load_config_capacity_script(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Read and validate entries.capacity_script from effective local-exec.json.

    Returns (abs_path, None) when validly configured, (None, None) when unset,
    or (None, 'capacity_source_invalid') when local-exec.json or the entry is invalid.
    """
    from . import exec_local_config

    resolve_dir = _readings_attr("resolve_config_dir", resolve_config_dir)
    read_obj = _readings_attr("read_config_object", read_config_object)
    cfg_path = resolve_dir(config_dir=config_dir, env=env) / "local-exec.json"
    try:
        doc = read_obj(cfg_path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, None
        if exc.kind == "config_dir_invalid":
            try:
                os.lstat(cfg_path)
            except FileNotFoundError:
                return None, None
            except OSError:
                pass
        return None, "capacity_source_invalid"
    if "entries" not in doc:
        return None, None
    raw_entries = doc["entries"]
    if not isinstance(raw_entries, Mapping):
        return None, "capacity_source_invalid"
    cap_raw = raw_entries.get("capacity_script")
    if cap_raw is None:
        return None, None
    try:
        validated = exec_local_config._validate_abs_config_path(
            cap_raw, "entries.capacity_script", "invalid_exec_config"
        )
    except exec_local_config.ExecLocalError:
        return None, "capacity_source_invalid"
    return validated, None


def _validate_script_file(script: str, *, expand_user: bool = True) -> Tuple[Optional[str], Optional[str]]:
    if not script or "\x00" in script:
        return None, "capacity_source_missing"
    expanded = os.path.expanduser(script) if expand_user else script
    try:
        st = os.stat(expanded)
    except OSError:
        return None, "capacity_source_missing"
    if not stat.S_ISREG(st.st_mode):
        return None, "capacity_source_missing"
    if not (st.st_mode & 0o111) or not os.access(expanded, os.X_OK):
        return None, "capacity_source_not_executable"
    return expanded, None


def _default_capacity_script(
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    env_override = _readings_attr("_env_capacity_script", _env_capacity_script)(env)
    if env_override is not None:
        return env_override
    load_cfg = _readings_attr("_load_config_capacity_script", _load_config_capacity_script)
    cfg_script, cfg_err = load_cfg(config_dir=config_dir, env=env)
    return None if cfg_err is not None else cfg_script


def _resolve_capacity_script(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    if capacity_script is not None:
        raw = os.fspath(capacity_script) if isinstance(capacity_script, os.PathLike) else capacity_script
        cleaned = raw.strip() if isinstance(raw, str) else ""
        return cleaned or None
    return _readings_attr("_default_capacity_script", _default_capacity_script)(config_dir=config_dir, env=env)


def _validate_capacity_script(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    validate_file = _readings_attr("_validate_script_file", _validate_script_file)
    if capacity_script is not None:
        script = _readings_attr("_resolve_capacity_script", _resolve_capacity_script)(capacity_script)
        if script is None:
            return None, "capacity_source_missing"
        return validate_file(script, expand_user=True)
    env_script = _readings_attr("_env_capacity_script", _env_capacity_script)(env)
    if env_script is not None:
        return validate_file(env_script, expand_user=True)
    load_cfg = _readings_attr("_load_config_capacity_script", _load_config_capacity_script)
    cfg_script, cfg_err = load_cfg(config_dir=config_dir, env=env)
    if cfg_err is not None:
        return None, cfg_err
    if cfg_script is None:
        return None, "capacity_source_missing"
    return validate_file(cfg_script, expand_user=False)


def _resolve_capacity_source(
    capacity_script: Optional[Any] = None,
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str], str]:
    from . import gateway_snapshot

    validate_file = _readings_attr("_validate_script_file", _validate_script_file)
    if capacity_script is not None:
        text = _readings_attr("_resolve_capacity_script", _resolve_capacity_script)(capacity_script)
        if text:
            return (*validate_file(text, expand_user=True), "script")
    else:
        env_script = _readings_attr("_env_capacity_script", _env_capacity_script)(env)
        if env_script is not None:
            return (*validate_file(env_script, expand_user=True), "script")
        load_cfg = _readings_attr("_load_config_capacity_script", _load_config_capacity_script)
        cfg_script, cfg_err = load_cfg(config_dir=config_dir, env=env)
        if cfg_err is not None:
            return None, cfg_err, "script"
        if cfg_script is not None:
            return (*validate_file(cfg_script, expand_user=False), "script")
    loaded, err = gateway_snapshot.load_gateway_snapshot_config(config_dir=config_dir, env=env)
    if err is None and loaded is not None:
        return None, None, "gateway"
    return None, "capacity_source_missing", "none"


def _remote_load_missing(now_dt: datetime, reason: str) -> Dict[str, Any]:
    host = _readings_attr("REMOTE_LOAD_HOST", REMOTE_LOAD_HOST)
    iso_utc = _readings_attr("_iso_utc", _iso_utc)
    return {"host": host, "state": "missing", "load_1m": None,
            "taken_at": iso_utc(now_dt), "reason": reason}


def _remote_load_host_alias(config_dir: Any = None) -> Tuple[Optional[str], Optional[str], bool]:
    """Return (alias, missing_reason, configured) from the remote_dispatch entry of local-exec.json.

    configured is False only when local-exec.json does not exist or has no remote dispatch entry
    at all (no remote_dispatch, remote_dispatch_by_lane or remote_host key): then there is no ssh
    alias to read the host through and the snapshot carries no remote load field. Any present but
    unreadable or invalid entry is configured and yields a missing reading (fail closed).
    """
    from . import remote_dispatch

    resolve_dir = _readings_attr("resolve_config_dir", resolve_config_dir)
    read_obj = _readings_attr("read_config_object", read_config_object)
    try:
        doc = read_obj(resolve_dir(config_dir) / "local-exec.json")
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, None, False
        return None, "remote_host_config_invalid", True
    if not any(key in doc for key in ("remote_dispatch", "remote_dispatch_by_lane", "remote_host")):
        return None, None, False
    cfg, err = remote_dispatch.load_remote_config(config_dir, require_worktree=False)
    if err == "missing_exec_config":
        return None, "remote_host_config_invalid", True
    if err is not None:
        return None, f"remote_host_config_invalid:{err}", True
    host = cfg.get("host") if isinstance(cfg, dict) else None
    if not isinstance(host, str) or not remote_dispatch._HOST_ALIAS_RE.fullmatch(host):
        return None, "remote_host_unconfigured", True
    return host, None, True


def _remote_load_cache_path(explicit: Optional[Path], config_dir: Any) -> Optional[Path]:
    if explicit is not None:
        return Path(explicit)
    raw = (os.environ.get("WORKRO_STATE_DIR") or "").strip()
    resolve_dir = _readings_attr("resolve_config_dir", resolve_config_dir)
    cache_file = _readings_attr("REMOTE_LOAD_CACHE_FILE", REMOTE_LOAD_CACHE_FILE)
    state_dir = Path(raw).expanduser() if raw else resolve_dir(config_dir) / "state"
    return state_dir / cache_file if state_dir.is_dir() else None


def _remote_load_cache_key(alias: str) -> str:
    return hashlib.sha256(("remote-load:" + alias).encode("utf-8")).hexdigest()[:32]


def _valid_remote_load_reading(reading: Any) -> bool:
    host = _readings_attr("REMOTE_LOAD_HOST", REMOTE_LOAD_HOST)
    parse_iso = _readings_attr("_parse_iso", _parse_iso)
    if not isinstance(reading, dict) or reading.get("host") != host:
        return False
    if not isinstance(reading.get("taken_at"), str) or parse_iso(reading["taken_at"]) is None:
        return False
    load = reading.get("load_1m")
    if reading.get("state") == "ok":
        finite_num = _readings_attr("_finite_remote_load_number", _finite_remote_load_number)
        return finite_num(load) and load >= 0 and reading.get("reason") is None
    clean_text = _readings_attr("_clean_limit_text", _clean_limit_text)
    return reading.get("state") == "missing" and load is None and clean_text(reading.get("reason"))


def _read_remote_load_cache(path: Optional[Path], key: str, now_dt: datetime, cache_s: float) -> Optional[Dict[str, Any]]:
    if path is None:
        return None
    io_mod = _readings_attr("sys_io", sys_io)
    try:
        raw = io_mod.read_regular_nofollow(path, max_bytes=64 * 1024)
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    valid_fn = _readings_attr("_valid_remote_load_reading", _valid_remote_load_reading)
    if not isinstance(doc, dict) or doc.get("key") != key or not valid_fn(doc.get("reading")):
        return None
    reading = doc["reading"]
    taken = _readings_attr("_parse_iso", _parse_iso)(reading["taken_at"])
    age = (now_dt - taken).total_seconds()
    return dict(reading) if 0 <= age < cache_s else None


def _write_remote_load_cache(path: Optional[Path], key: str, reading: Dict[str, Any]) -> None:
    """Best-effort atomic 0600 write with fsync; a failed write only costs a later fresh read."""
    if path is None:
        return
    io_mod = _readings_attr("sys_io", sys_io)
    try:
        io_mod.atomic_write_text(
            path,
            json.dumps({"key": key, "reading": reading}, sort_keys=True),
            mode=0o600,
            mkdir=False,
        )
    except OSError:
        pass


def remote_load_reading(
    now: Optional[datetime] = None, *, run_cmd: Optional[RunCmdFn] = None,
    reader: Optional[Callable[[], Tuple[int, str]]] = None, config_dir: Any = None,
    cache_path: Optional[Path] = None, cache_s: float = REMOTE_LOAD_CACHE_S,
) -> Optional[Dict[str, Any]]:
    """Read the remote host's 1-minute load average, cached for at most cache_s seconds.

    reader, when given, replaces the ssh call (tests inject it); otherwise the read runs over ssh
    with BatchMode and a connect timeout, the same call shape remote_dispatch uses, to the host
    alias of the remote_dispatch entry in local-exec.json. Returns None when no remote dispatch
    entry is configured. A failed, unparsable or timed-out read is recorded as missing with a reason.
    """
    now_dt = _readings_attr("_now_utc", _now_utc)(now)
    missing_fn = _readings_attr("_remote_load_missing", _remote_load_missing)
    cache_key_fn = _readings_attr("_remote_load_cache_key", _remote_load_cache_key)
    if reader is None:
        alias, missing_reason, configured = _readings_attr("_remote_load_host_alias", _remote_load_host_alias)(config_dir)
        if not configured:
            return None
        if missing_reason is not None:
            return missing_fn(now_dt, missing_reason)
        key = cache_key_fn(alias)
        runner = run_cmd or _readings_attr("_default_run_cmd", _default_run_cmd)
        remote_cmd = _readings_attr("_REMOTE_LOAD_COMMAND", _REMOTE_LOAD_COMMAND)
        remote_timeout = _readings_attr("REMOTE_LOAD_TIMEOUT_S", REMOTE_LOAD_TIMEOUT_S)
        argv = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", alias, remote_cmd]
        call = lambda: runner(argv, remote_timeout, None)  # noqa: E731
    else:
        key = cache_key_fn("injected")
        call = reader
    path = _readings_attr("_remote_load_cache_path", _remote_load_cache_path)(cache_path, config_dir)
    max_cache_s = _readings_attr("REMOTE_LOAD_CACHE_S", REMOTE_LOAD_CACHE_S)
    cached = _readings_attr("_read_remote_load_cache", _read_remote_load_cache)(path, key, now_dt, min(cache_s, max_cache_s))
    if cached is not None:
        return cached
    try:
        rc, out = call()
    except subprocess.TimeoutExpired:
        reading = missing_fn(now_dt, "remote_load_timeout")
    except (OSError, ValueError, TypeError):
        reading = missing_fn(now_dt, "remote_load_unreachable")
    else:
        load = _readings_attr("parse_loadavg", parse_loadavg)(out) if rc == 0 else None
        if rc != 0:
            reading = missing_fn(now_dt, "remote_load_read_failed")
        elif load is None:
            reading = missing_fn(now_dt, "remote_load_unparsable")
        else:
            host = _readings_attr("REMOTE_LOAD_HOST", REMOTE_LOAD_HOST)
            iso_utc = _readings_attr("_iso_utc", _iso_utc)
            reading = {"host": host, "state": "ok", "load_1m": load,
                       "taken_at": iso_utc(now_dt), "reason": None}
    _readings_attr("_write_remote_load_cache", _write_remote_load_cache)(path, key, reading)
    return reading


def _load_config_argv(
    key: str,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    from . import gateway_snapshot

    resolve_dir = _readings_attr("resolve_config_dir", resolve_config_dir)
    read_obj = _readings_attr("read_config_object", read_config_object)
    cfg_path = resolve_dir(config_dir=config_dir, env=env) / "config.json"
    try:
        doc = read_obj(cfg_path)
    except ConfigFileError:
        return None
    if key not in doc:
        return None
    argv, err = gateway_snapshot.validate_gateway_argv(doc[key])
    if err is not None or not argv:
        return None
    return argv


def _load_claude_usage_argv(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    return _readings_attr("_load_config_argv", _load_config_argv)("claude_usage_argv", config_dir=config_dir, env=env)


def _load_orca_oauth_accounts_argv(
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, ...]]:
    return _readings_attr("_load_config_argv", _load_config_argv)("orca_oauth_accounts_argv", config_dir=config_dir, env=env)


def _claude_probe_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    src = os.environ if base_env is None else base_env
    child_env: Dict[str, str] = {}
    for key in _readings_attr("_CLAUDE_PROBE_ENV_KEYS", _CLAUDE_PROBE_ENV_KEYS):
        val = src.get(key)
        if isinstance(val, str) and val and "\x00" not in val:
            child_env[key] = val
    if "PATH" not in child_env:
        child_env["PATH"] = os.defpath
    return child_env


def _probe_orca_oauth_accounts(
    now_dt: datetime,
    readings_map: Optional[Dict[str, Any]],
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[Callable[..., Any]] = None,
    timeout_s: float = DEFAULT_CLAUDE_USAGE_TIMEOUT_S,
    max_output_bytes: int = DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES,
) -> Optional[List[Dict[str, Any]]]:
    from . import gateway_snapshot

    argv = _readings_attr("_load_orca_oauth_accounts_argv", _load_orca_oauth_accounts_argv)(config_dir=config_dir, env=env)
    if not argv:
        return None
    meta = _readings_attr("_orca_oauth_probe_meta", _orca_oauth_probe_meta)(readings_map)
    if meta is None:
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return None
    max_timeout = _readings_attr("MAX_CLAUDE_USAGE_TIMEOUT_S", MAX_CLAUDE_USAGE_TIMEOUT_S)
    eff_timeout = min(float(timeout_s), max_timeout)
    if type(max_output_bytes) is not int or max_output_bytes <= 0:
        return None
    max_bytes_cap = _readings_attr("DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES", DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES)
    eff_max_bytes = min(max_output_bytes, max_bytes_cap)
    exec_fn = runner if runner is not None else gateway_snapshot._run_bounded
    child_env = _readings_attr("_claude_probe_env", _claude_probe_env)(env)
    out, err = gateway_snapshot._invoke_source(exec_fn, list(argv), eff_timeout, eff_max_bytes, child_env)
    if err is not None or out is None:
        return None
    return _readings_attr("_parse_orca_oauth_accounts", _parse_orca_oauth_accounts)(out, now_dt, meta)


def _probe_claude_usage_7d(
    *,
    config_dir: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
    runner: Optional[Callable[..., Any]] = None,
    timeout_s: float = DEFAULT_CLAUDE_USAGE_TIMEOUT_S,
    max_output_bytes: int = DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES,
) -> Optional[Any]:
    from . import gateway_snapshot

    argv = _readings_attr("_load_claude_usage_argv", _load_claude_usage_argv)(config_dir=config_dir, env=env)
    if not argv:
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return None
    max_timeout = _readings_attr("MAX_CLAUDE_USAGE_TIMEOUT_S", MAX_CLAUDE_USAGE_TIMEOUT_S)
    eff_timeout = min(float(timeout_s), max_timeout)
    if type(max_output_bytes) is not int or max_output_bytes <= 0:
        return None
    max_bytes_cap = _readings_attr("DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES", DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES)
    eff_max_bytes = min(max_output_bytes, max_bytes_cap)
    exec_fn = runner if runner is not None else gateway_snapshot._run_bounded
    child_env = _readings_attr("_claude_probe_env", _claude_probe_env)(env)
    out, err = gateway_snapshot._invoke_source(exec_fn, list(argv), eff_timeout, eff_max_bytes, child_env)
    if err is not None or out is None:
        return None
    return _readings_attr("_parse_claude_usage_probe", _parse_claude_usage_probe)(out)


def _ps_fields(text: str, width: int):
    for line in text.splitlines():
        parts = line.strip().split(None, width - 1)
        if len(parts) >= width and parts[0].isdigit():
            yield parts


def _advance_option(tokens: Sequence[str], index: int, value_flags: Optional[Sequence[str]] = None, sticky: Sequence[str] = ()) -> int:
    token = tokens[index]
    if "=" in token or index + 1 >= len(tokens):
        return index + 1
    nxt = tokens[index + 1]
    takes_value = not nxt.startswith("-") and (nxt not in sticky if value_flags is None else token.split("=", 1)[0] in value_flags)
    return index + (2 if takes_value else 1)


def _option_before_positional(tokens: Sequence[str], hits: Sequence[str], sticky: Sequence[str] = ()) -> bool:
    advance = _readings_attr("_advance_option", _advance_option)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return False
        if token in hits:
            return True
        if not token.startswith("-"):
            return False
        index = advance(tokens, index, None, sticky)
    return False


def _has_task_marker_before_dash(tokens: Sequence[str]) -> bool:
    marker_tokens = _readings_attr("_GLOBAL_TASK_MARKER_TOKENS", _GLOBAL_TASK_MARKER_TOKENS)
    marker_prefixes = _readings_attr("_GLOBAL_TASK_MARKER_PREFIXES", _GLOBAL_TASK_MARKER_PREFIXES)
    for token in tokens:
        if token == "--":
            return False
        if token in marker_tokens or token.startswith(marker_prefixes):
            return True
    return False


def _first_positional_subcmd(tokens: Sequence[str], exe_name: str) -> Optional[str]:
    task_flags = _readings_attr("_CLI_TASK_FLAGS", _CLI_TASK_FLAGS).get(exe_name, frozenset())
    value_flags = _readings_attr("_CLI_VALUE_FLAGS", _CLI_VALUE_FLAGS).get(exe_name, frozenset())
    persistent = _readings_attr("_PERSISTENT_ACP_SUBCMDS", _PERSISTENT_ACP_SUBCMDS).get(exe_name, ())
    advance = _readings_attr("_advance_option", _advance_option)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            nxt = tokens[index + 1] if index + 1 < len(tokens) else None
            return nxt if nxt in persistent else None
        if token.split("=", 1)[0] in task_flags:
            return None
        if not token.startswith("-"):
            return token
        index = advance(tokens, index, value_flags)
    return None


def _rest_tokens_for_comm(comm_clean: str, comm_base: str, args_clean: str, tokens: Sequence[str]) -> List[str]:
    if comm_clean and args_clean.startswith(comm_clean):
        return args_clean[len(comm_clean):].split()
    if tokens and os.path.basename(tokens[0]).lstrip("-") == comm_base:
        return list(tokens[1:])
    marker = "/" + comm_base if comm_base and args_clean else ""
    idx = 0
    while marker:
        pos = args_clean.find(marker, idx)
        if pos < 0:
            break
        end = pos + len(marker)
        if end == len(args_clean) or args_clean[end] in " \t":
            return args_clean[end:].split()
        idx = pos + 1
    return list(tokens)


def _match_exec_and_args(exe_name: str, rest_tokens: Sequence[str]) -> bool:
    if exe_name == "cursor-agent-worker":
        return False
    persistent = _readings_attr("_PERSISTENT_ACP_SUBCMDS", _PERSISTENT_ACP_SUBCMDS).get(exe_name)
    if persistent is not None:
        if _readings_attr("_has_task_marker_before_dash", _has_task_marker_before_dash)(rest_tokens):
            return True
        if exe_name == "grok":
            return list(rest_tokens) not in (["agent"], ["agent", "stdio"])
        return _readings_attr("_first_positional_subcmd", _first_positional_subcmd)(rest_tokens, exe_name) not in persistent
    if exe_name in _readings_attr("_DIRECT_TARGETS", _DIRECT_TARGETS):
        return True
    option_before = _readings_attr("_option_before_positional", _option_before_positional)
    if exe_name == "claude":
        return option_before(rest_tokens, ("-p", "--print"))
    return exe_name == "codex" and option_before(rest_tokens, ("exec",), ("exec",))


def _interp_kind(head: str) -> Optional[str]:
    shell_interps = _readings_attr("_SHELL_INTERPS", _SHELL_INTERPS)
    js_interps = _readings_attr("_JS_INTERPS", _JS_INTERPS)
    py_interps = _readings_attr("_PY_INTERPS", _PY_INTERPS)
    for kind, names in (("env", ("env",)), ("shell", shell_interps), ("js", js_interps), ("py", py_interps)):
        if head in names:
            return kind
    return None


def _skip_interp_flags(
    rest: Sequence[str], abort_flags: Sequence[str], value_flags: Sequence[str] = (),
    short_abort_chars: str = "", skip_assignments: bool = False,
) -> Optional[int]:
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            return index + 1
        if token in abort_flags:
            return None
        if token in value_flags:
            index += 2
            continue
        short = short_abort_chars and token.startswith("-") and not token.startswith("--") and len(token) > 1
        if short and any(ch in short_abort_chars for ch in token[1:]):
            return None
        if token.startswith("-") or (skip_assignments and "=" in token and not token.startswith("/")):
            index += 1
            continue
        return index
    return None


def _unwrap_interpreter(tokens: Sequence[str], depth: int = 0) -> Optional[Tuple[str, List[str]]]:
    if not tokens or depth > 3:
        return None
    head = os.path.basename(tokens[0]).lstrip("-")
    rest = list(tokens[1:])
    kind = _readings_attr("_interp_kind", _interp_kind)(head)
    if kind is None:
        return head, rest
    abort, values, shorts, assignments = _readings_attr("_INTERP_SKIP", _INTERP_SKIP)[kind]
    skip_flags = _readings_attr("_skip_interp_flags", _skip_interp_flags)
    idx = skip_flags(rest, abort, values, short_abort_chars=shorts, skip_assignments=assignments)
    if idx is None or idx >= len(rest):
        return None
    if kind == "env":
        return _readings_attr("_unwrap_interpreter", _unwrap_interpreter)(rest[idx:], depth + 1)
    return os.path.basename(rest[idx]), rest[idx + 1:]


def _direct_rest(comm_clean: str, args_clean: str, tokens: Sequence[str]) -> List[str]:
    if comm_clean and args_clean.startswith(comm_clean):
        return args_clean[len(comm_clean):].split()
    return list(tokens[1:])


def _is_external_exec_proc(comm: str, args: str) -> bool:
    comm_clean, args_clean = comm.strip(), args.strip()
    comm_base = os.path.basename(comm_clean).lstrip("-")
    tokens = args_clean.split() if args_clean else []
    if comm_base == "cursor-agent-worker":
        return False
    match_exec = _readings_attr("_match_exec_and_args", _match_exec_and_args)
    if comm_base in _readings_attr("_DIRECT_TARGETS", _DIRECT_TARGETS):
        if comm_base not in _readings_attr("_PERSISTENT_ACP_SUBCMDS", _PERSISTENT_ACP_SUBCMDS):
            return True
        rest_for_comm = _readings_attr("_rest_tokens_for_comm", _rest_tokens_for_comm)
        return match_exec(comm_base, rest_for_comm(comm_clean, comm_base, args_clean, tokens))
    if comm_base in ("claude", "codex"):
        direct_rest = _readings_attr("_direct_rest", _direct_rest)
        return match_exec(comm_base, direct_rest(comm_clean, args_clean, tokens))
    if _readings_attr("_interp_kind", _interp_kind)(comm_base) is None or not tokens:
        return False
    unwrap = _readings_attr("_unwrap_interpreter", _unwrap_interpreter)
    unwrapped = unwrap(tokens)
    if unwrapped is None or unwrapped[0] == "cursor-agent-worker":
        return False
    exe_name, rest = unwrapped
    if match_exec(exe_name, rest):
        return True
    if exe_name != "orca-provider-exec" or "--" not in rest:
        return False
    inner = rest[rest.index("--") + 1:]
    inner_unwrapped = unwrap(inner) if inner else None
    return inner_unwrapped is not None and match_exec(inner_unwrapped[0], inner_unwrapped[1])


def count_external_procs_from_ps(
    comm_output: str, args_output: str, self_pid: Optional[int] = None,
) -> Optional[int]:
    if not isinstance(comm_output, str) or not isinstance(args_output, str):
        return None
    skip_pid = os.getpid() if self_pid is None else self_pid
    ps_fields = _readings_attr("_ps_fields", _ps_fields)
    is_external = _readings_attr("_is_external_exec_proc", _is_external_exec_proc)
    args_by_pid = {int(parts[0]): parts[1] for parts in ps_fields(args_output, 2)}
    count = 0
    saw_row = False
    for parts in ps_fields(comm_output, 3):
        saw_row = True
        pid = int(parts[0])
        if pid != skip_pid and not parts[1].startswith("Z") and is_external(parts[2], args_by_pid.get(pid, "")):
            count += 1
    if not saw_row and comm_output.strip():
        return None
    return count


def _default_run_cmd(
    argv: Sequence[str], timeout: Optional[float] = None, env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str]:
    subproc = _readings_attr("subprocess", subprocess)
    proc = subproc.run(
        list(argv), stdin=subproc.DEVNULL, stdout=subproc.PIPE, stderr=subproc.PIPE, timeout=timeout, env=env,
    )
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


def _collect_accounts(
    run_cmd: RunCmdFn, now_dt: datetime, freshness_s: int, capacity_script: Optional[str] = None,
    readings_map: Optional[Dict[str, Any]] = None,
    claude_usage_runner: Optional[Callable[..., Any]] = None,
    config_dir: Optional[Any] = None,
    orca_oauth_runner: Optional[Callable[..., Any]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    eff_config_dir = config_dir.strip() or None if isinstance(config_dir, str) else config_dir
    validate_script = _readings_attr("_validate_capacity_script", _validate_capacity_script)
    script, err = validate_script(capacity_script, config_dir=eff_config_dir)
    if err is not None or script is None:
        return [], None, False
    env = dict(os.environ)
    if eff_config_dir is not None:
        resolve_dir = _readings_attr("resolve_config_dir", resolve_config_dir)
        env["WORKRO_CONFIG_DIR"] = os.fspath(resolve_dir(config_dir=eff_config_dir))
    env["WF_CAPACITY_MAX_AGE_SEC"] = str(int(freshness_s))
    cap_timeout = _readings_attr("DEFAULT_CAPACITY_TIMEOUT_S", DEFAULT_CAPACITY_TIMEOUT_S)
    try:
        rc, out = run_cmd(["bash", script, "summary"], cap_timeout, env)
    except (OSError, subprocess.TimeoutExpired):
        return [], None, False
    if not isinstance(out, str):
        return [], None, False
    probe_claude = _readings_attr("_probe_claude_usage_7d", _probe_claude_usage_7d)
    probe_fn = (lambda: probe_claude(config_dir=config_dir, runner=claude_usage_runner)) if rc == 0 else None
    parse_summary = _readings_attr("_parse_capacity_summary_with_meta", _parse_capacity_summary_with_meta)
    accounts, generated_at, is_fresh = parse_summary(
        out, now=now_dt, freshness_s=freshness_s, readings_map=readings_map,
        claude_7d_probe=probe_fn,
    )
    if rc != 0:
        _readings_attr("_force_unknown", _force_unknown)(accounts)
        return accounts, generated_at, False
    if is_fresh and freshness_s > 0:
        probe_orca = _readings_attr("_probe_orca_oauth_accounts", _probe_orca_oauth_accounts)
        probed = probe_orca(
            now_dt, readings_map, config_dir=config_dir, runner=orca_oauth_runner,
        )
        if probed:
            _readings_attr("_merge_probed_accounts", _merge_probed_accounts)(accounts, probed)
    return accounts, generated_at, is_fresh


def _local_worker_kind(worker: Any) -> Optional[str]:
    if not isinstance(worker, dict) or str(worker.get("host") or "local").strip().lower() != "local":
        return None
    terminal = str(worker.get("terminalState") or "").strip().lower()
    terminal_states = _readings_attr("_TERMINAL_WORKER_STATES", _TERMINAL_WORKER_STATES)
    if (terminal and terminal != "active") or str(worker.get("state") or "").strip().lower() in terminal_states:
        return None
    liveness = str(worker.get("liveness") or "").strip().lower()
    if liveness == "exited":
        return None
    agent = worker.get("agent")
    if liveness == "unverifiable" and not (isinstance(agent, str) and bool(agent.strip())):
        return "orphan"
    return "active"


def _collect_active_workers(run_cmd: RunCmdFn, orca_cmd: Optional[str] = None) -> Tuple[Optional[int], Optional[int]]:
    exe = orca_cmd or (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    active_ids, no_agent_ids = set(), set()
    active_anonymous = no_agent_anonymous = 0
    cursor: Optional[str] = None
    max_pages = _readings_attr("MAX_ORCA_PAGES", MAX_ORCA_PAGES)
    orca_timeout = _readings_attr("DEFAULT_ORCA_TIMEOUT_S", DEFAULT_ORCA_TIMEOUT_S)
    worker_kind = _readings_attr("_local_worker_kind", _local_worker_kind)
    for _page in range(max_pages):
        argv = [exe, "orchestration", "worker-list", "--environment", "local", "--terminal-state", "active", "--limit", "100", "--json"]
        if cursor:
            argv.extend(["--cursor", cursor])
        try:
            rc, out = run_cmd(argv, orca_timeout, None)
            doc = json.loads(out) if rc == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None, None
        result = doc.get("result") if isinstance(doc, dict) and doc.get("ok") is True else None
        workers = result.get("workers") if isinstance(result, dict) else None
        if not isinstance(workers, list):
            return None, None
        for worker in workers:
            kind = worker_kind(worker)
            if kind is None:
                continue
            wid = worker.get("dispatchId")
            bucket = no_agent_ids if kind == "orphan" else active_ids
            if isinstance(wid, str) and wid:
                bucket.add(wid)
            elif kind == "orphan":
                no_agent_anonymous += 1
            else:
                active_anonymous += 1
        next_cursor = result.get("nextCursor")
        if not next_cursor:
            return len(active_ids) + active_anonymous, len(no_agent_ids) + no_agent_anonymous
        if not isinstance(next_cursor, str) or next_cursor == cursor:
            return None, None
        cursor = next_cursor
    return None, None


def _invoke_text(run_cmd: RunCmdFn, argv: Sequence[str], timeout: float) -> Optional[str]:
    try:
        rc, out = run_cmd(argv, timeout, None)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out if rc == 0 else None


def _collect_external_procs(run_cmd: RunCmdFn) -> Optional[int]:
    invoke = _readings_attr("_invoke_text", _invoke_text)
    ps_timeout = _readings_attr("DEFAULT_PS_TIMEOUT_S", DEFAULT_PS_TIMEOUT_S)
    comm_out = invoke(run_cmd, ["ps", "-ww", "-eo", "pid=,stat=,comm="], ps_timeout)
    args_out = None if comm_out is None else invoke(run_cmd, ["ps", "-ww", "-eo", "pid=,args="], ps_timeout)
    if comm_out is None or args_out is None:
        return None
    return _readings_attr("count_external_procs_from_ps", count_external_procs_from_ps)(comm_out, args_out)


def _collect_local(
    run_cmd: RunCmdFn, max_active_workers: int, max_external_procs: int,
    orca_cmd: Optional[str] = None, limits_valid: bool = True,
) -> Dict[str, Any]:
    active_workers, orphans_excluded = _readings_attr("_collect_active_workers", _collect_active_workers)(run_cmd, orca_cmd=orca_cmd)
    external_procs = _readings_attr("_collect_external_procs", _collect_external_procs)(run_cmd)
    missing = not limits_valid or active_workers is None or orphans_excluded is None or external_procs is None
    if missing:
        state = "unknown"
    elif active_workers >= max_active_workers or external_procs >= max_external_procs:
        state = "exhausted"
    else:
        state = "enough"
    return {
        "active_workers": active_workers, "orphans_excluded": orphans_excluded,
        "external_procs": external_procs, "state": state,
    }


_ORIG_ATTRS.update(globals())
