"""Bounded lane health probe for `workro probe` and `workro doctor --probe` (stdlib only).

Probes configured lanes with bounded timeouts (at most 30s per probe) by reusing:
- `scripts/probe-local.sh` for Orca entries,
- `agy-dispatch.sh quota` for Agy entries, and
- a one-line no-op prompt through the lane CLI for local agent CLIs.

Zero credential reads: key paths are checked by existence only (`os.stat` via
`os.path.isfile`); credential files are never opened, read, or printed.

With `apply=True`, `lanes.json` is backed up first, then statuses are atomically
rewritten (`stopped` on failure, `live` on pass) while keeping `lanes.json`
strictly valid against `workro.schema.LANES` and `workro.route._valid_lanes_config`.
Structured `probe_reason` and `probed_at` are recorded in every lane result.
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

from . import policy, route, schema

MAX_PROBE_TIMEOUT_S: float = 30.0
DEFAULT_PROBE_TIMEOUT_S: float = 30.0
DEFAULT_MAX_OUTPUT_BYTES: int = 65536
PROBE_PROMPT: str = "Reply with OK."
VALID_LANE_STATUSES: FrozenSet[str] = frozenset({
    "live",
    "entry_present_unprobed",
    "stopped",
    "forbidden",
})

_AUTH_401_RE = re.compile(
    r"(?i)(?:\bhttp(?:/\d(?:\.\d)?)?\s*401\b|\bstatus(?:\s*code)?\s*[=:]\s*401\b|\b401\b|\bunauthorized\b|\binvalid[_\s-]?api[_\s-]?key\b|\bauthentication[_\s-]?failed\b|\bauth[_\s-]?failed\b)"
)
_AUTH_403_RE = re.compile(
    r"(?i)(?:\bhttp(?:/\d(?:\.\d)?)?\s*403\b|\bstatus(?:\s*code)?\s*[=:]\s*403\b|\b403\b|\bforbidden\b|\baccess[_\s-]?denied\b)"
)
_UNREACHABLE_RE = re.compile(
    r"(?i)(?:\bcommand\s+not\s+found\b|\bno\s+such\s+file\b|\bnot\s+executable\b|\bpermission\s+denied\b|\bconnection\s+refused\b|\beconnrefused\b|\bunreachable\b|\benetunreach\b|\behostunreach\b|\bcould\s+not\s+resolve\b|\bname\s+or\s+service\s+not\s+known\b|\bfailed\s+to\s+connect\b)"
)
_TIMEOUT_RE = re.compile(r"(?i)(?:\btimed\s*out\b|\btimeout\b|\bdeadline\s+exceeded\b)")


@dataclass(frozen=True)
class LaneProbeResult:
    lane_id: str
    agent: str
    placement: str
    previous_status: str
    status: str
    ok: bool
    skipped: bool
    probe_kind: str
    probe_reason: str
    probed_at: str
    changed: bool
    duration_ms: int
    remediation: str = ""

    def to_dict(self) -> Dict[str, Any]:
        row: Dict[str, Any] = {
            "lane_id": self.lane_id,
            "agent": self.agent,
            "placement": self.placement,
            "previous_status": self.previous_status,
            "status": self.status,
            "ok": self.ok,
            "skipped": self.skipped,
            "probe_kind": self.probe_kind,
            "probe_reason": self.probe_reason,
            "probed_at": self.probed_at,
            "changed": self.changed,
            "duration_ms": self.duration_ms,
        }
        if self.remediation:
            row["remediation"] = self.remediation
        return row


CODEX_GATEWAY_PROVIDER: str = "magpie"
CODEX_GATEWAY_REMEDIATION: str = "magpie codex <model>"
_CODEX_CONFIG_MAX_LINE: int = 64 * 1024
_CODEX_CONFIG_MAX_TOP_LEVEL: int = 1024 * 1024
# Rule 1 of the recognizer contract: a bare `model_provider` key, a single-line
# basic or literal string without escapes, optional blanks and trailing comment.
_CODEX_PROVIDER_LINE_RE = re.compile(
    r"^[ \t]*model_provider[ \t]*=[ \t]*(?:\"([^\"\\]*)\"|'([^']*)')[ \t]*(?:#.*)?$"
)
_CODEX_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+(?:[ \t]*\.[ \t]*[A-Za-z0-9_-]+)*$")
_CODEX_MULTILINE_DELIMITERS = ('"' * 3, "'" * 3)


class _CodexConfigUnrecognized(Exception):
    """Top-level region of a codex config.toml falls outside the strict recognizer."""


def _codex_config_result(ok: bool, reason: str, remediation: str = "") -> Dict[str, Any]:
    return {"ok": ok, "reason": reason, "remediation": remediation}


def _bracket_delta(line: str) -> int:
    """Net `[`/`{` minus `]`/`}` outside single-line strings and comments.

    Raises `_CodexConfigUnrecognized` on an escape sequence inside a basic string
    or an unterminated string; multiline delimiters are rejected by the caller.
    """
    delta = 0
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "#":
            break
        if ch in ("'", '"'):
            close = line.find(ch, i + 1)
            if close < 0:
                raise _CodexConfigUnrecognized()
            if ch == '"' and "\\" in line[i + 1:close]:
                raise _CodexConfigUnrecognized()
            i = close + 1
            continue
        if ch in "[{":
            delta += 1
        elif ch in "]}":
            delta -= 1
        i += 1
    return delta


def _recognize_codex_provider(handle: Any) -> str:
    """Strictly recognize the top-level `model_provider` of a codex config.toml.

    Intentionally narrower than TOML. Returns "magpie" when exactly one rule-1
    line selects magpie, "other" for a rule-1 line with another value, and
    "absent" when no top-level line names model_provider. Raises
    `_CodexConfigUnrecognized` for every other shape of the top-level region
    (multiline delimiters, quoted keys, escapes, other value forms, duplicates,
    nested or ambiguous lines). Reads only up to the first section header.
    """
    depth = 0
    total = 0
    provider_values: List[str] = []
    while True:
        raw = handle.readline(_CODEX_CONFIG_MAX_LINE + 1)
        if not raw:
            break
        total += len(raw)
        if total > _CODEX_CONFIG_MAX_TOP_LEVEL or len(raw) > _CODEX_CONFIG_MAX_LINE:
            raise _CodexConfigUnrecognized()
        if raw.endswith("\r\n"):
            line = raw[:-2]
        elif raw.endswith("\n"):
            line = raw[:-1]
        else:
            line = raw
        if any(d in line for d in _CODEX_MULTILINE_DELIMITERS) or "\r" in line or "\ufffd" in line:
            raise _CodexConfigUnrecognized()
        stripped = line.strip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            if depth != 0:
                raise _CodexConfigUnrecognized()
            break
        depth_before = depth
        depth += _bracket_delta(line)
        if depth < 0:
            raise _CodexConfigUnrecognized()
        key_part = line.split("=", 1)[0]
        if depth_before == 0:
            if "=" not in line or not _CODEX_BARE_KEY_RE.match(key_part.strip(" \t")):
                # Quoted keys, keys with quoted parts, or lines that are not key/value.
                raise _CodexConfigUnrecognized()
        if "model_provider" not in key_part:
            continue
        match = _CODEX_PROVIDER_LINE_RE.match(line) if depth_before == 0 else None
        if match is None:
            raise _CodexConfigUnrecognized()
        provider_values.append(match.group(1) if match.group(1) is not None else match.group(2))
    if depth != 0 or len(provider_values) > 1:
        raise _CodexConfigUnrecognized()
    if not provider_values:
        return "absent"
    return "magpie" if provider_values[0] == CODEX_GATEWAY_PROVIDER else "other"


def _codex_config_symlink_component(path_str: str) -> Optional[bool]:
    """Return True when `path_str` or an existing parent component is a symlink.

    Each component of the non-normalized absolute path is checked with lstat,
    and the resolved real path must equal the lexically absolute path. Returns
    None when a component cannot be inspected for a reason other than absence.
    """
    absolute = path_str if os.path.isabs(path_str) else os.path.join(os.getcwd(), path_str)
    prefix = os.sep
    for part in (p for p in absolute.split(os.sep) if p):
        prefix = os.path.join(prefix, part)
        try:
            st = os.lstat(prefix)
        except FileNotFoundError:
            break
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return True
    return os.path.realpath(absolute) != os.path.abspath(absolute)


def check_codex_gateway_config(config_toml_path: Union[str, Path]) -> Dict[str, Any]:
    """Read-only check that a Codex `config.toml` points at the magpie gateway.

    Refuses the path when it or any existing parent directory is a symlink, opens
    only `config_toml_path` (never following a symlink, refusing non-regular
    files), and applies a strict recognizer to the top-level region before the
    first section header. Never prints or returns file contents, and the
    remediation hint is always the magpie codex command, never a login command.
    """
    path_str = os.fspath(config_toml_path)
    symlinked = _codex_config_symlink_component(path_str)
    if symlinked is None:
        return _codex_config_result(False, "codex_config_unreadable")
    if symlinked:
        return _codex_config_result(False, "codex_config_symlink_refused")
    try:
        lst = os.lstat(path_str)
    except FileNotFoundError:
        return _codex_config_result(False, "codex_config_missing", CODEX_GATEWAY_REMEDIATION)
    except OSError:
        return _codex_config_result(False, "codex_config_unreadable")
    if stat.S_ISLNK(lst.st_mode):
        return _codex_config_result(False, "codex_config_symlink_refused")
    if not stat.S_ISREG(lst.st_mode):
        return _codex_config_result(False, "codex_config_refused")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path_str, flags)
    except FileNotFoundError:
        return _codex_config_result(False, "codex_config_missing", CODEX_GATEWAY_REMEDIATION)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return _codex_config_result(False, "codex_config_symlink_refused")
        return _codex_config_result(False, "codex_config_unreadable")
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return _codex_config_result(False, "codex_config_unreadable")
    if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino):
        os.close(fd)
        return _codex_config_result(False, "codex_config_refused")
    try:
        with io.open(fd, "r", encoding="utf-8", errors="replace", newline="") as handle:
            provider = _recognize_codex_provider(handle)
    except _CodexConfigUnrecognized:
        return _codex_config_result(False, "codex_config_unrecognized", CODEX_GATEWAY_REMEDIATION)
    except (OSError, ValueError):
        return _codex_config_result(False, "codex_config_unreadable")
    if provider == "magpie":
        return _codex_config_result(True, "ok")
    return _codex_config_result(False, "codex_magpie_disconnected", CODEX_GATEWAY_REMEDIATION)


def _load_codex_config_paths(
    config_dir: Path,
    explicit_paths: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """Merge optional `codex_config_paths` from config.json with explicit overrides."""
    merged: Dict[str, str] = {}
    try:
        cfg = policy.read_optional_config_object(config_dir / "config.json")
    except policy.ConfigFileError:
        cfg = {}
    sources: List[Any] = []
    if isinstance(cfg, Mapping):
        sources.append(cfg.get("codex_config_paths"))
    sources.append(explicit_paths)
    for raw_map in sources:
        if isinstance(raw_map, Mapping):
            for k, v in raw_map.items():
                if isinstance(k, str) and k.strip() and type(v) is str and v.strip():
                    merged[k.strip()] = v.strip()
    return merged


def _default_codex_config_path(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return Codex's own default config.toml location ($CODEX_HOME or ~/.codex)."""
    source = os.environ if env is None else env
    codex_home = source.get("CODEX_HOME")
    if isinstance(codex_home, str) and codex_home.strip():
        return os.path.join(_expand_path(codex_home.strip(), env=env), "config.toml")
    home = source.get("HOME")
    if isinstance(home, str) and home.strip():
        return os.path.join(home.strip(), ".codex", "config.toml")
    return None


def _codex_gateway_config_path(
    lane: Mapping[str, Any],
    codex_config_paths: Mapping[str, str],
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Return the config.toml path to check for a gateway-keyed codex lane, else None.

    An explicit `codex_config_paths` entry (by lane id, account_lane, or agent)
    wins; otherwise Codex's default location is used so the check never silently
    skips a gateway lane.
    """
    if lane.get("agent") != "codex" or lane.get("key") != "gateway":
        return None
    for candidate in (lane.get("id"), lane.get("account_lane"), lane.get("agent")):
        if isinstance(candidate, str) and candidate.strip() in codex_config_paths:
            return _expand_path(codex_config_paths[candidate.strip()], env=env)
    return _default_codex_config_path(env=env)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _iso_utc(dt: Optional[datetime] = None) -> str:
    instant = datetime.now(timezone.utc) if dt is None else dt.astimezone(timezone.utc)
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_timeout_s(timeout_s: Any) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError("probe timeout_s must be a positive finite number <= 30")
    val = float(timeout_s)
    if not math.isfinite(val) or val <= 0.0 or val > MAX_PROBE_TIMEOUT_S:
        raise ValueError(f"probe timeout_s must be > 0 and <= {int(MAX_PROBE_TIMEOUT_S)}")
    return val


def _effective_lane_timeout(lane: Mapping[str, Any], base_timeout_s: float) -> float:
    raw = lane.get("timeout_s")
    if not isinstance(raw, bool) and isinstance(raw, (int, float)):
        val = float(raw)
        if math.isfinite(val) and val > 0.0:
            return min(val, base_timeout_s, MAX_PROBE_TIMEOUT_S)
    return min(base_timeout_s, MAX_PROBE_TIMEOUT_S)


def _expand_path(raw: str, env: Optional[Mapping[str, str]] = None) -> str:
    if raw.startswith("~/"):
        home = (env.get("HOME") if env is not None else None) or os.environ.get("HOME")
        if isinstance(home, str) and home:
            return os.path.join(home, raw[2:])
    return os.path.expanduser(raw)


def _looks_like_path(raw: Any) -> bool:
    if type(raw) is not str or not raw or raw != raw.strip():
        return False
    return raw.startswith(("/", "~/", "./", "../")) or "/" in raw or "\\" in raw


def _key_file_exists(raw_path: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Check key file existence strictly via stat metadata; never open or read the file."""
    expanded = _expand_path(raw_path, env=env)
    try:
        st = os.stat(expanded)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _load_optional_key_paths(
    config_dir: Path,
    explicit_key_paths: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    try:
        cfg = policy.read_optional_config_object(config_dir / "config.json")
    except policy.ConfigFileError:
        cfg = {}
    if isinstance(cfg, Mapping):
        for field_name in ("key_paths", "lane_key_paths"):
            raw_map = cfg.get(field_name)
            if isinstance(raw_map, Mapping):
                for k, v in raw_map.items():
                    if isinstance(k, str) and k.strip():
                        merged[k.strip()] = v
    if isinstance(explicit_key_paths, Mapping):
        for k, v in explicit_key_paths.items():
            if isinstance(k, str) and k.strip():
                merged[k.strip()] = v
    return merged


def _check_lane_key_exists(
    lane: Mapping[str, Any],
    *,
    key_paths: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True if key is absent-not-applicable or exists on disk; never opens any file."""
    raw_key = lane.get("key")
    if raw_key == "none":
        return True

    if _looks_like_path(raw_key):
        return _key_file_exists(str(raw_key), env=env)

    lookup_keys: List[str] = []
    for candidate in (
        lane.get("id"),
        raw_key if isinstance(raw_key, str) and raw_key not in ("", "none") else None,
        lane.get("account_lane"),
        lane.get("agent"),
    ):
        if isinstance(candidate, str) and candidate.strip() and candidate.strip() not in lookup_keys:
            lookup_keys.append(candidate.strip())

    for lookup in lookup_keys:
        if lookup in key_paths:
            path_val = key_paths[lookup]
            if type(path_val) is not str or not path_val.strip():
                return False
            return _key_file_exists(path_val.strip(), env=env)
    return True


def _load_local_exec_hints(config_dir: Path) -> Tuple[Optional[str], Optional[str], Dict[str, str]]:
    """Read optional orca_cmd and agy-dispatch script paths from local-exec.json (read-only)."""
    orca_cmd: Optional[str] = None
    default_remote_script: Optional[str] = None
    by_lane_script: Dict[str, str] = {}
    try:
        doc = policy.read_optional_config_object(config_dir / "local-exec.json")
    except policy.ConfigFileError:
        return orca_cmd, default_remote_script, by_lane_script
    if not isinstance(doc, Mapping):
        return orca_cmd, default_remote_script, by_lane_script

    entries = doc.get("entries")
    if isinstance(entries, Mapping):
        raw_orca = entries.get("orca_cmd")
        if isinstance(raw_orca, str) and raw_orca.strip():
            orca_cmd = raw_orca.strip()

    rd = doc.get("remote_dispatch")
    if isinstance(rd, Mapping) and isinstance(rd.get("script"), str) and rd["script"].strip():
        default_remote_script = rd["script"].strip()
    elif isinstance(doc.get("remote_dispatch_script"), str) and doc["remote_dispatch_script"].strip():
        default_remote_script = doc["remote_dispatch_script"].strip()

    by_lane = doc.get("remote_dispatch_by_lane")
    if isinstance(by_lane, Mapping):
        for lane_id, spec in by_lane.items():
            if isinstance(lane_id, str) and isinstance(spec, Mapping):
                raw_script = spec.get("script")
                if isinstance(raw_script, str) and raw_script.strip():
                    by_lane_script[lane_id] = raw_script.strip()

    return orca_cmd, default_remote_script, by_lane_script


def _resolve_agy_dispatch_script(
    lane_id: str,
    entry_cmd: Optional[str],
    *,
    default_remote_script: Optional[str],
    by_lane_script: Mapping[str, str],
    env: Optional[Mapping[str, str]] = None,
) -> str:
    if lane_id in by_lane_script:
        return by_lane_script[lane_id]
    if entry_cmd and os.path.basename(entry_cmd) == "agy-dispatch.sh":
        if os.path.isabs(entry_cmd):
            return entry_cmd
        if default_remote_script:
            return default_remote_script
        vendor_root = (env.get("WORKRO_VENDOR_ROOT") if env is not None else None) or os.environ.get("WORKRO_VENDOR_ROOT")
        if isinstance(vendor_root, str) and vendor_root.strip():
            candidate = os.path.join(vendor_root.strip(), entry_cmd)
            if os.path.isfile(candidate):
                return candidate
        repo = _repo_root()
        for rel in (repo / entry_cmd, repo / "vendor" / "legacy" / entry_cmd):
            if rel.is_file():
                return str(rel)
        return entry_cmd
    if default_remote_script:
        return default_remote_script
    vendor_root = (env.get("WORKRO_VENDOR_ROOT") if env is not None else None) or os.environ.get("WORKRO_VENDOR_ROOT")
    if isinstance(vendor_root, str) and vendor_root.strip():
        candidate = os.path.join(vendor_root.strip(), "scripts", "cloud", "agy-dispatch.sh")
        if os.path.isfile(candidate):
            return candidate
    repo = _repo_root()
    vendored = repo / "vendor" / "legacy" / "scripts" / "cloud" / "agy-dispatch.sh"
    if vendored.is_file():
        return str(vendored)
    return str(repo / "scripts" / "cloud" / "agy-dispatch.sh")


def _build_probe_command(
    lane: Mapping[str, Any],
    *,
    tmp_dir: str,
    orca_cmd: Optional[str],
    default_remote_script: Optional[str],
    by_lane_script: Mapping[str, str],
    timeout_s: float,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[List[str]], str, Dict[str, str]]:
    """Build `(argv, probe_kind, extra_env)` for a lane, or `(None, kind, {})` if unreachable."""
    lane_id = str(lane.get("id") or "")
    agent = str(lane.get("agent") or "")
    raw_entry = lane.get("entry")
    if type(raw_entry) is not str or not raw_entry.strip():
        return None, "entry_cli", {}

    try:
        tokens = shlex.split(raw_entry.strip())
    except ValueError:
        return None, "entry_cli", {}
    if not tokens:
        return None, "entry_cli", {}

    cmd0 = tokens[0]
    cmd0_base = os.path.basename(cmd0)
    extra_env: Dict[str, str] = {
        "WORKRO_PROBE_LANE_ID": lane_id,
        "WORKRO_PROBE_AGENT": agent,
    }

    # 1. Orca entry -> reuse scripts/probe-local.sh with an isolated temp --output path.
    if cmd0_base == "orca" or cmd0_base == "probe-local.sh":
        script_path = cmd0 if cmd0_base == "probe-local.sh" else str(_repo_root() / "scripts" / "probe-local.sh")
        safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", lane_id) or "lane"
        out_path = os.path.join(tmp_dir, f"probe-local-{safe_id}.md")
        extra_env["WORKRO_PROBE_TIMEOUT_MS"] = str(max(1000, int(min(timeout_s, MAX_PROBE_TIMEOUT_S) * 1000)))
        if orca_cmd and not (env and env.get("ORCA_CLI_COMMAND")):
            extra_env["ORCA_CLI_COMMAND"] = orca_cmd
        return [script_path, "--output", out_path], "orca", extra_env

    # 2. Agy entry -> reuse agy-dispatch.sh quota.
    if cmd0_base == "agy-dispatch.sh" or agent == "agy":
        script_path = _resolve_agy_dispatch_script(
            lane_id,
            cmd0,
            default_remote_script=default_remote_script,
            by_lane_script=by_lane_script,
            env=env,
        )
        return [script_path, "quota"], "agy", extra_env

    # 3. Keyless VM python helper script (non-mutating reachability probe).
    if cmd0_base == "keyless_entry.py":
        script_path = cmd0 if os.path.isabs(cmd0) else str(_repo_root() / cmd0)
        return [sys.executable, "-I", "-B", script_path, "--help"], "entry_cli", extra_env

    # 4. Local agent CLI (or other agent CLI) -> one-line no-op prompt.
    if agent == "codex" or cmd0_base == "codex":
        if "exec" in tokens[1:]:
            return [*tokens, PROBE_PROMPT], "local_cli", extra_env
        return [*tokens, "exec", PROBE_PROMPT], "local_cli", extra_env

    if "-p" in tokens[1:] or "--print" in tokens[1:]:
        return [*tokens, PROBE_PROMPT], "local_cli", extra_env
    return [*tokens, "-p", PROBE_PROMPT], "local_cli", extra_env


def _kill_process_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _default_probe_runner(
    argv: Sequence[str],
    *,
    timeout: float,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[int, str, str]:
    eff_timeout = _validate_timeout_s(timeout)
    run_env = dict(os.environ if env is None else env)
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=run_env,
        start_new_session=True,
    )
    try:
        out_b, err_b = proc.communicate(timeout=eff_timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise
    out = out_b[:DEFAULT_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace") if out_b else ""
    err = err_b[:DEFAULT_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace") if err_b else ""
    return proc.returncode, out, err


def _invoke_runner(
    runner: Optional[Callable[..., Any]],
    argv: Sequence[str],
    *,
    timeout_s: float,
    env: Mapping[str, str],
) -> Tuple[Optional[int], str, str, Optional[str]]:
    """Invoke custom or default runner and normalize to `(rc, stdout, stderr, err_kind)`."""
    eff_timeout = _validate_timeout_s(timeout_s)
    exec_fn = _default_probe_runner if runner is None else runner
    try:
        try:
            raw = exec_fn(list(argv), timeout=eff_timeout, env=dict(env))
        except TypeError:
            try:
                raw = exec_fn(list(argv), cwd=None, env=dict(env), timeout=eff_timeout)
            except TypeError:
                raw = exec_fn(list(argv), eff_timeout, dict(env))
    except (subprocess.TimeoutExpired, TimeoutError):
        return None, "", "", "timeout"
    except (FileNotFoundError, PermissionError, OSError):
        return None, "", "", "unreachable"
    except Exception:
        return None, "", "", "error"

    if hasattr(raw, "returncode") and hasattr(raw, "stdout"):
        rc = raw.returncode
        out = raw.stdout if isinstance(raw.stdout, str) else ""
        raw_err = getattr(raw, "stderr", "")
        err = raw_err if isinstance(raw_err, str) else ""
    elif isinstance(raw, tuple) and len(raw) == 2:
        rc, out = raw
        err = ""
    elif isinstance(raw, tuple) and len(raw) == 3:
        rc, out, err = raw
    else:
        return None, "", "", "error"

    if rc is None and isinstance(err, str) and _TIMEOUT_RE.search(err):
        return None, "", "", "timeout"
    if isinstance(rc, bool) or not isinstance(rc, int):
        return None, "", "", "error"
    if not isinstance(out, str):
        out = ""
    if not isinstance(err, str):
        err = ""
    return rc, out, err, None


def _classify_failure(rc: Optional[int], stdout: str, stderr: str, err_kind: Optional[str]) -> str:
    """Map runner failure signals into a fixed structured snake_case `probe_reason`."""
    if err_kind == "timeout" or rc == 124:
        return "probe_timeout"
    if err_kind == "unreachable" or rc in (126, 127):
        return "entry_unreachable"

    combined = f"{stderr}\n{stdout}"
    if _AUTH_401_RE.search(combined):
        return "auth_failed_401"
    if _AUTH_403_RE.search(combined):
        return "auth_failed_403"
    if _TIMEOUT_RE.search(combined):
        return "probe_timeout"
    if _UNREACHABLE_RE.search(combined):
        return "entry_unreachable"
    return "probe_failed"


def _lane_can_be_live(lane: Mapping[str, Any]) -> bool:
    candidate = copy.deepcopy(dict(lane))
    candidate["status"] = "live"
    return schema.validate(candidate, schema.LANE) or schema.validate(candidate, route._LANE)


def _probe_single_lane(
    lane: Mapping[str, Any],
    *,
    tmp_dir: str,
    key_paths: Mapping[str, Any],
    orca_cmd: Optional[str],
    default_remote_script: Optional[str],
    by_lane_script: Mapping[str, str],
    timeout_s: float,
    runner: Optional[Callable[..., Any]],
    env: Optional[Mapping[str, str]],
    now_fn: Callable[[], datetime],
    codex_config_paths: Optional[Mapping[str, str]] = None,
) -> LaneProbeResult:
    t0 = time.monotonic()
    lane_id = str(lane.get("id") or "")
    agent = str(lane.get("agent") or "")
    placement = str(lane.get("placement") or "")
    prev_status = str(lane.get("status") or "")

    def _finish(
        *,
        status: str,
        ok: bool,
        skipped: bool,
        probe_kind: str,
        probe_reason: str,
        remediation: str = "",
    ) -> LaneProbeResult:
        elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
        return LaneProbeResult(
            lane_id=lane_id,
            agent=agent,
            placement=placement,
            previous_status=prev_status,
            status=status,
            ok=ok,
            skipped=skipped,
            probe_kind=probe_kind,
            probe_reason=probe_reason,
            probed_at=_iso_utc(now_fn()),
            changed=(status != prev_status),
            duration_ms=elapsed_ms,
            remediation=remediation,
        )

    if prev_status == "forbidden":
        return _finish(
            status="forbidden",
            ok=False,
            skipped=True,
            probe_kind="skipped",
            probe_reason="lane_forbidden",
        )

    eff_timeout = _effective_lane_timeout(lane, timeout_s)
    argv, probe_kind, extra_env = _build_probe_command(
        lane,
        tmp_dir=tmp_dir,
        orca_cmd=orca_cmd,
        default_remote_script=default_remote_script,
        by_lane_script=by_lane_script,
        timeout_s=eff_timeout,
        env=env,
    )

    if not _check_lane_key_exists(lane, key_paths=key_paths, env=env):
        return _finish(
            status="stopped",
            ok=False,
            skipped=False,
            probe_kind=probe_kind,
            probe_reason="missing_key",
        )

    codex_cfg_path = _codex_gateway_config_path(lane, codex_config_paths or {}, env=env)
    if codex_cfg_path is not None:
        gateway_check = check_codex_gateway_config(codex_cfg_path)
        if not gateway_check["ok"]:
            return _finish(
                status="stopped",
                ok=False,
                skipped=False,
                probe_kind=probe_kind,
                probe_reason=str(gateway_check["reason"]),
                remediation=str(gateway_check.get("remediation") or ""),
            )

    if argv is None:
        return _finish(
            status="stopped",
            ok=False,
            skipped=False,
            probe_kind=probe_kind,
            probe_reason="entry_unreachable",
        )

    child_env = dict(os.environ if env is None else env)
    child_env.update(extra_env)
    rc, stdout, stderr, err_kind = _invoke_runner(
        runner,
        argv,
        timeout_s=eff_timeout,
        env=child_env,
    )
    if err_kind is None and rc == 0:
        if not _lane_can_be_live(lane):
            return _finish(
                status="stopped",
                ok=False,
                skipped=False,
                probe_kind=probe_kind,
                probe_reason="lane_schema_incomplete",
            )
        return _finish(
            status="live",
            ok=True,
            skipped=False,
            probe_kind=probe_kind,
            probe_reason="ok",
        )

    reason = _classify_failure(rc, stdout, stderr, err_kind)
    return _finish(
        status="stopped",
        ok=False,
        skipped=False,
        probe_kind=probe_kind,
        probe_reason=reason,
    )


def _read_regular_bytes(path: Path) -> Tuple[bytes, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        kind = "symlink rejected" if exc.errno == errno.ELOOP else "unreadable"
        raise policy.ConfigFileError(kind, path) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise policy.ConfigFileError("not a regular file", path)
        chunks: List[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)


def _write_backup_file(lanes_path: Path, raw_bytes: bytes, stamp: str) -> Path:
    """Write an exclusive, fsynced backup next to `lanes.json` before any change."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    base_name = f"{lanes_path.name}.bak.{stamp}"
    for seq in range(0, 1000):
        name = base_name if seq == 0 else f"{base_name}.{seq}"
        backup_path = lanes_path.parent / name
        try:
            fd = os.open(str(backup_path), flags, 0o600)
        except FileExistsError:
            continue
        except OSError as exc:
            raise OSError(f"failed to create backup {backup_path.name}: {exc}") from exc
        try:
            view = memoryview(raw_bytes)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        except Exception:
            try:
                os.unlink(str(backup_path))
            except OSError:
                pass
            raise
        finally:
            os.close(fd)
        return backup_path
    raise OSError("unable to allocate unique backup filename for lanes.json")


def _atomic_write_json(path: Path, payload_bytes: bytes, mode: int) -> None:
    if path.is_symlink():
        raise policy.ConfigFileError("symlink rejected", path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp.", dir=str(path.parent))
    try:
        try:
            view = memoryview(payload_bytes)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, mode or 0o600)
            os.fsync(fd)
        finally:
            os.close(fd)
        if path.is_symlink():
            raise policy.ConfigFileError("symlink rejected", path)
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _valid_lanes_doc(doc: Mapping[str, Any], *, require_base_schema: bool) -> bool:
    if require_base_schema and not schema.validate(doc, schema.LANES):
        return False
    return route._valid_lanes_config(doc)


def probe_lanes(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    apply: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    key_paths: Optional[Mapping[str, Any]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    codex_config_paths: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Probe all configured lanes in `lanes.json` and optionally apply status updates.

    Without `apply=True`, this function is strictly read-only.
    With `apply=True`, `lanes.json` is backed up before any atomic rewrite, and
    the rewritten document is validated against the existing lanes schema before
    replacing `lanes.json`.
    """
    eff_timeout = _validate_timeout_s(timeout_s)
    clock = (lambda: datetime.now(timezone.utc)) if now_fn is None else now_fn
    cfg_dir = policy.resolve_config_dir(config_dir=config_dir, env=env)
    lanes_path = cfg_dir / "lanes.json"

    lanes_doc = policy.read_config_object(lanes_path)
    if not route._valid_lanes_config(lanes_doc):
        raise policy.ConfigFileError("invalid lanes schema", lanes_path)
    passed_base_schema = schema.validate(lanes_doc, schema.LANES)

    merged_key_paths = _load_optional_key_paths(cfg_dir, explicit_key_paths=key_paths)
    orca_cmd, default_remote_script, by_lane_script = _load_local_exec_hints(cfg_dir)
    merged_codex_paths = _load_codex_config_paths(cfg_dir, explicit_paths=codex_config_paths)

    results: List[LaneProbeResult] = []
    with tempfile.TemporaryDirectory(prefix="workro-lane-probe-") as tmp_dir:
        real_tmp = os.path.realpath(tmp_dir)
        for lane in lanes_doc["lanes"]:
            results.append(
                _probe_single_lane(
                    lane,
                    tmp_dir=real_tmp,
                    key_paths=merged_key_paths,
                    orca_cmd=orca_cmd,
                    default_remote_script=default_remote_script,
                    by_lane_script=by_lane_script,
                    timeout_s=eff_timeout,
                    runner=runner,
                    env=env,
                    now_fn=clock,
                    codex_config_paths=merged_codex_paths,
                )
            )

    probed_at = _iso_utc(clock())
    backup_path_str: Optional[str] = None
    changed_count = sum(1 for item in results if item.changed)

    if apply:
        raw_bytes, orig_mode = _read_regular_bytes(lanes_path)
        updated_doc = copy.deepcopy(lanes_doc)
        by_id = {item.lane_id: item for item in results}
        for lane in updated_doc["lanes"]:
            item = by_id.get(str(lane.get("id") or ""))
            if item is None or item.skipped:
                continue
            if item.status not in VALID_LANE_STATUSES:
                raise ValueError(f"invalid target lane status: {item.status!r}")
            lane["status"] = item.status

        if not _valid_lanes_doc(updated_doc, require_base_schema=passed_base_schema):
            raise policy.ConfigFileError("rewritten lanes failed schema validation", lanes_path)

        if changed_count > 0:
            stamp = clock().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = _write_backup_file(lanes_path, raw_bytes, stamp)
            backup_path_str = str(backup_path)
            encoded = (json.dumps(updated_doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            _atomic_write_json(lanes_path, encoded, orig_mode)

    probed = [item for item in results if not item.skipped]
    all_ok = all(item.ok for item in probed)
    return {
        "ok": all_ok,
        "applied": bool(apply),
        "changed": changed_count,
        "backup_path": backup_path_str,
        "probed_at": probed_at,
        "results": [item.to_dict() for item in results],
    }


def format_probe_report(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable probe report with zero secrets."""
    lines: List[str] = []
    mode = "apply" if report.get("applied") else "report-only"
    status_label = "OK" if report.get("ok") else "DEGRADED"
    lines.append(
        f"workro probe ({mode}): {status_label} at {report.get('probed_at', '')}"
    )
    if report.get("backup_path"):
        lines.append(f"backup: {report['backup_path']}")
    for row in report.get("results") or ():
        prev = row.get("previous_status", "")
        curr = row.get("status", "")
        arrow = f"{prev} -> {curr}" if prev != curr else curr
        lines.append(
            f"  {row.get('lane_id', '')}: {arrow} "
            f"(reason={row.get('probe_reason', '')}, probed_at={row.get('probed_at', '')})"
        )
        if row.get("remediation"):
            lines.append(f"    remediation: {row['remediation']}")
    return "\n".join(lines) + "\n"
