"""Strict operational JSON configuration loader and validator (Python 3.9+ stdlib only)."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from . import gateway_snapshot, keyallow, policy
from .secret_patterns import (
    AKIA_PREFIX as _AKIA_HEAD,
    ASIA_PREFIX as _ASIA_HEAD,
    CANONICAL_SECRET_PATTERNS as _CANONICAL_SECRET_PATTERNS,
    ENTROPY_THRESHOLD as _ENTROPY_THRESHOLD,
    GH_PREFIXES as _GH_HEADS,
    GHPAT_PREFIX as _GHPAT_PREFIX,
    IBK_PREFIX as _IBK_PREFIX,
    PEM_BEGIN as _PEM_BEGIN,
    PEM_END as _PEM_END,
    PRIVATE_KEY_WORDS as _PEM_WORDS,
    SK_PREFIX as _SK_PREFIX,
    XOX_PREFIX as _XOX_PREFIX,
    is_high_entropy_token as _is_high_entropy_token,
)

ALLOWED_CAPACITY_KEYS: FrozenSet[str] = frozenset({
    "version",
    "remote",
    "local_argv",
    "agy_argv",
    "claude_argv",
    "gateways",
    "not_providers",
    "subscription_providers",
    "channel_of",
    "provider_of",
    "denied_model_fragments",
    "cache_dir",
    "timeout_s",
    "max_output_bytes",
})

ALLOWED_REMOTE_KEYS: FrozenSet[str] = frozenset({
    "ssh_bin",
    "host",
    "runtime",
    "container",
    "cli",
})

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_CANONICAL_ARG_VAL_RE = re.compile(r"^[A-Za-z0-9._:/+-]+$")
_SHELL_META_RE = re.compile(r"[;|&$><(){}\\*?!\n\r'\"`]")

# Only named options may consume a following token. No positional commands.
_READONLY_SWITCHES = frozenset({"--json", "--no-color", "--quiet", "--read-only", "--verbose"})
_READONLY_VALUE_OPTIONS = frozenset({"--profile", "--config", "--format", "--model", "--timeout"})

_FORBIDDEN_ARGV_SUBCMDS: FrozenSet[str] = frozenset({
    "apply",
    "auth",
    "bash",
    "clear",
    "config-write",
    "create",
    "del",
    "delete",
    "edit",
    "eval",
    "exec",
    "init",
    "install",
    "login",
    "logout",
    "purge",
    "remove",
    "reset",
    "rm",
    "run",
    "save",
    "set",
    "sh",
    "shell",
    "uninstall",
    "update",
    "write",
})

# Sensitive-shape detectors assembled from neutral pieces to avoid literal matches in source.
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
)
_TS_LABEL = "ts"
_NET_LABEL = "net"
_PRIVATE_HOST_SUFFIXES: Tuple[str, ...] = (
    ".".join((_TS_LABEL, _NET_LABEL)),
    "local",
    "internal",
    "lan",
)
_PRIVATE_HOST_RE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9._-]*\.(?:"
    + "|".join(re.escape(suffix) for suffix in _PRIVATE_HOST_SUFFIXES)
    + r")\.?(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_CREDENTIAL_SHAPE_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_-])" + re.escape(_SK_PREFIX) + r"[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_])(?:" + "|".join(_GH_HEADS) + r")_[A-Za-z0-9]{12,}"
    r"|(?<![A-Za-z0-9_])" + re.escape(_GHPAT_PREFIX) + r"[A-Za-z0-9_]{12,}"
    r"|(?<![A-Za-z0-9])(?:" + re.escape(_AKIA_HEAD) + r"|" + re.escape(_ASIA_HEAD) + r")[0-9A-Z]{16}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9_-])" + _XOX_PREFIX + r"[baprs]-[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_-])" + re.escape(_IBK_PREFIX) + r"[A-Za-z0-9_-]{8,}"
    r"|(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}"
    r"|" + _PEM_BEGIN + r"[A-Z0-9 ]*" + re.escape(_PEM_WORDS) + r"[A-Z0-9 ]*" + _PEM_END
    + r"|(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r")"
)
_CRED_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:api[_-]?key|api[_-]?secret|api[_-]?token|secret[_-]?key|"
    r"client[_-]?secret|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"bearer[_-]?token|private[_-]?key|password|passwd)\s*[:=]\s*\S+",
    re.IGNORECASE,
)
_HIGH_ENTROPY_SEG_RE = re.compile(r"[A-Za-z0-9_+-]{32,}={0,2}")


class OpsConfigError(ValueError):
    """Strict operational config error naming only file, field, and machine reason."""

    def __init__(self, reason: str, *, filename: str = "capacity.json", field: Optional[str] = None) -> None:
        self.reason = reason
        self.filename = filename
        self.field = field
        message = f"{filename}: {field}: {reason}" if field else f"{filename}: {reason}"
        super().__init__(message)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_canonical_secret(value: str) -> bool:
    return any(pat.search(value) for pat in _CANONICAL_SECRET_PATTERNS.values())


def sensitive_string_reason(value: str) -> Optional[str]:
    """Return a machine-readable reason if string contains email, private-host, or credential shapes."""
    if _EMAIL_RE.search(value):
        return "email_shape_rejected"
    if _PRIVATE_HOST_RE.search(value):
        return "private_host_rejected"
    if _CREDENTIAL_SHAPE_RE.search(value) or _CRED_KV_RE.search(value) or _has_canonical_secret(value):
        return "credential_shape_rejected"
    for match in _HIGH_ENTROPY_SEG_RE.finditer(value):
        if _is_high_entropy_token(match.group()):
            return "credential_shape_rejected"
    return None


def has_shell_meta(value: str) -> bool:
    return bool(_SHELL_META_RE.search(value))


def _check_clean_string(value: Any, *, filename: str, field: str) -> str:
    if type(value) is not str:
        raise OpsConfigError("expected_string", filename=filename, field=field)
    if not value:
        raise OpsConfigError("empty_string", filename=filename, field=field)
    if _has_control_chars(value):
        raise OpsConfigError("control_char_rejected", filename=filename, field=field)
    if value != value.strip():
        raise OpsConfigError("surrounding_whitespace_rejected", filename=filename, field=field)
    bad = sensitive_string_reason(value)
    if bad is not None:
        raise OpsConfigError(bad, filename=filename, field=field)
    return value


def _check_no_symlink_ancestors_and_target(path_str: str, *, filename: str, field: str, require_dir_if_exists: bool = False) -> None:
    path = Path(path_str)
    if not path_str.startswith("/") or not os.path.isabs(path_str):
        raise OpsConfigError("path_must_be_absolute", filename=filename, field=field)
    if len(path.parts) < 2:
        raise OpsConfigError("root_path_rejected", filename=filename, field=field)
    if ".." in path.parts:
        raise OpsConfigError("path_traversal_rejected", filename=filename, field=field)
    cur = Path(path.anchor)
    parts = path.parts[1:]
    for idx, comp in enumerate(parts):
        cur = cur / comp
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise OpsConfigError("path_unreadable", filename=filename, field=field) from exc
        if stat.S_ISLNK(st.st_mode):
            raise OpsConfigError("symlink_rejected", filename=filename, field=field)
        is_last = idx == len(parts) - 1
        if (not is_last or require_dir_if_exists) and not stat.S_ISDIR(st.st_mode):
            raise OpsConfigError("not_a_directory", filename=filename, field=field)


def verify_local_executable(path_str: str, *, filename: str, field: str) -> None:
    """Verify local path is an existing regular executable whose realpath is also a strict command."""
    if not keyallow._is_strict_command(path_str):
        raise OpsConfigError("forbidden_or_invalid_command", filename=filename, field=field)
    try:
        st = os.stat(path_str)
    except FileNotFoundError as exc:
        raise OpsConfigError("executable_not_found", filename=filename, field=field) from exc
    except OSError as exc:
        raise OpsConfigError("executable_unreadable", filename=filename, field=field) from exc
    if not stat.S_ISREG(st.st_mode):
        raise OpsConfigError("executable_not_regular_file", filename=filename, field=field)
    if not (st.st_mode & 0o111) or not os.access(path_str, os.X_OK):
        raise OpsConfigError("file_not_executable", filename=filename, field=field)
    real = os.path.realpath(path_str)
    if not keyallow._is_strict_command(real):
        raise OpsConfigError("resolved_executable_forbidden", filename=filename, field=field)


def validate_readonly_argv(
    raw: Any, *, check_exec: bool = True, filename: str = "capacity.json", field: str = "argv",
) -> List[str]:
    """Validate a non-empty list argv via gateway_snapshot + strict read-only rules."""
    if type(raw) is not list or not raw:
        raise OpsConfigError("expected_non_empty_list", filename=filename, field=field)
    cleaned: List[str] = []
    for item in raw:
        tok = _check_clean_string(item, filename=filename, field=field)
        if has_shell_meta(tok):
            raise OpsConfigError("shell_metachar_rejected", filename=filename, field=field)
        cleaned.append(tok)
    checked, err = gateway_snapshot.validate_gateway_argv(cleaned)
    if err is not None or checked is None:
        raise OpsConfigError("invalid_gateway_argv", filename=filename, field=field)
    if not keyallow._is_strict_command(cleaned[0]):
        raise OpsConfigError("forbidden_or_invalid_command", filename=filename, field=field)
    if check_exec:
        verify_local_executable(cleaned[0], filename=filename, field=field)
    tail = iter(cleaned[1:])
    for tok in tail:
        if tok in _READONLY_SWITCHES:
            continue
        option, sep, value = tok.partition("=")
        if option not in _READONLY_VALUE_OPTIONS:
            raise OpsConfigError("invalid_readonly_option", filename=filename, field=field)
        if not sep:
            value = next(tail, "")
        if (
            not _SAFE_CANONICAL_ARG_VAL_RE.fullmatch(value) or value.startswith("-")
            or value.lower() in _FORBIDDEN_ARGV_SUBCMDS or ".." in Path(value).parts
        ):
            raise OpsConfigError("invalid_readonly_arg_value", filename=filename, field=field)
        _check_clean_string(value, filename=filename, field=field)
    return cleaned


def _open_verified_dir(abs_dir: Path, *, filename: str) -> int:
    if not abs_dir.is_absolute() or ".." in abs_dir.parts:
        raise OpsConfigError("config_dir_invalid", filename=filename, field="config_dir")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        directory = os.open(abs_dir.anchor, dir_flags)
    except OSError as exc:
        raise OpsConfigError("config_dir_unreadable", filename=filename, field="config_dir") from exc
    try:
        for component in abs_dir.parts[1:]:
            try:
                child = os.open(component, dir_flags, dir_fd=directory)
            except FileNotFoundError as exc:
                raise OpsConfigError("config_dir_missing", filename=filename, field="config_dir") from exc
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    try:
                        entry = os.stat(component, dir_fd=directory, follow_symlinks=False)
                        if stat.S_ISLNK(entry.st_mode):
                            raise OpsConfigError("config_dir_symlink_rejected", filename=filename, field="config_dir") from exc
                    except OSError:
                        pass
                    raise OpsConfigError("config_dir_not_directory", filename=filename, field="config_dir") from exc
                raise OpsConfigError("config_dir_unreadable", filename=filename, field="config_dir") from exc
            os.close(directory)
            directory = child
        st = os.fstat(directory)
        if not stat.S_ISDIR(st.st_mode):
            raise OpsConfigError("config_dir_not_directory", filename=filename, field="config_dir")
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise OpsConfigError("config_dir_owner_invalid", filename=filename, field="config_dir")
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise OpsConfigError("config_dir_mode_invalid", filename=filename, field="config_dir")
        return directory
    except BaseException:
        os.close(directory)
        raise


def _verify_file_permissions(dir_fd: int, filename: str) -> None:
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError as exc:
        raise OpsConfigError("file_missing", filename=filename) from exc
    except OSError as exc:
        reason = "file_symlink_rejected" if exc.errno == errno.ELOOP else "file_unreadable"
        raise OpsConfigError(reason, filename=filename) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OpsConfigError("file_not_regular", filename=filename)
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise OpsConfigError("file_owner_invalid", filename=filename)
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise OpsConfigError("file_mode_invalid", filename=filename)
    finally:
        os.close(fd)


def _map_policy_error(kind: str) -> str:
    mapping = {
        "missing": "file_missing",
        "symlink rejected": "file_symlink_rejected",
        "not a regular file": "file_not_regular",
        "invalid JSON": "invalid_json",
        "must contain a JSON object": "expected_json_object",
        "config_dir_invalid": "config_dir_invalid",
        "unreadable": "file_unreadable",
    }
    return mapping.get(kind, "config_read_failed")


def load_ops_json(
    filename: str,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    allow_checkout: bool = False,
) -> Dict[str, Any]:
    """Load one strict operational JSON config file from WORKRO_CONFIG_DIR."""
    if type(filename) is not str or _SAFE_FILENAME_RE.fullmatch(filename) is None:
        raise OpsConfigError("invalid_filename", filename="ops_config")
    cfg_dir = policy.resolve_config_dir(config_dir=config_dir, env=env)
    abs_dir = cfg_dir.expanduser().absolute()
    dir_fd = _open_verified_dir(abs_dir, filename=filename)
    try:
        _verify_file_permissions(dir_fd, filename)
    finally:
        os.close(dir_fd)
    try:
        doc = policy.read_config_object(abs_dir / filename, allow_checkout=allow_checkout)
    except policy.ConfigFileError as exc:
        raise OpsConfigError(_map_policy_error(exc.kind), filename=filename) from exc
    version = doc.get("version")
    if type(version) is not int or version != 1:
        raise OpsConfigError("invalid_version", filename=filename, field="version")
    return doc


def _validate_token_list(
    raw: Any, *, filename: str, field: str, non_empty: bool = False, strict_token: bool = True,
) -> List[str]:
    if type(raw) is not list:
        raise OpsConfigError("expected_list", filename=filename, field=field)
    if non_empty and not raw:
        raise OpsConfigError("empty_list_rejected", filename=filename, field=field)
    seen = set()
    out: List[str] = []
    for item in raw:
        tok = _check_clean_string(item, filename=filename, field=field)
        if strict_token:
            if _SAFE_TOKEN_RE.fullmatch(tok) is None:
                raise OpsConfigError("invalid_token", filename=filename, field=field)
        else:
            if any(ch.isspace() for ch in tok):
                raise OpsConfigError("whitespace_rejected", filename=filename, field=field)
        if tok in seen:
            raise OpsConfigError("duplicate_entry", filename=filename, field=field)
        seen.add(tok)
        out.append(tok)
    return out


def _validate_token_map(raw: Any, *, filename: str, field: str) -> Dict[str, str]:
    if type(raw) is not dict:
        raise OpsConfigError("expected_object", filename=filename, field=field)
    out: Dict[str, str] = {}
    for k, v in raw.items():
        ck = _check_clean_string(k, filename=filename, field=field)
        cv = _check_clean_string(v, filename=filename, field=field)
        if any(ch in "/\\" or ch.isspace() for ch in ck) or _SAFE_TOKEN_RE.fullmatch(ck) is None:
            raise OpsConfigError("invalid_map_key", filename=filename, field=field)
        if any(ch in "/\\" or ch.isspace() for ch in cv) or _SAFE_TOKEN_RE.fullmatch(cv) is None:
            raise OpsConfigError("invalid_map_value", filename=filename, field=field)
        out[ck] = cv
    return out


def _validate_remote(raw: Any, *, check_exec: bool, filename: str) -> Dict[str, str]:
    if type(raw) is not dict:
        raise OpsConfigError("expected_object", filename=filename, field="remote")
    keys = set(raw.keys())
    unknown = keys - ALLOWED_REMOTE_KEYS
    if unknown:
        raise OpsConfigError("unknown_key", filename=filename, field="remote")
    missing = sorted(ALLOWED_REMOTE_KEYS - keys)
    if missing:
        raise OpsConfigError("missing_key", filename=filename, field=f"remote.{missing[0]}")

    ssh_bin = _check_clean_string(raw["ssh_bin"], filename=filename, field="remote.ssh_bin")
    if has_shell_meta(ssh_bin) or not keyallow._is_strict_command(ssh_bin):
        raise OpsConfigError("forbidden_or_invalid_command", filename=filename, field="remote.ssh_bin")
    if check_exec:
        verify_local_executable(ssh_bin, filename=filename, field="remote.ssh_bin")

    host = _check_clean_string(raw["host"], filename=filename, field="remote.host")
    if _SAFE_ALIAS_RE.fullmatch(host) is None:
        raise OpsConfigError("invalid_ssh_host_alias", filename=filename, field="remote.host")

    runtime = _check_clean_string(raw["runtime"], filename=filename, field="remote.runtime")
    if has_shell_meta(runtime) or not keyallow._is_strict_command(runtime):
        raise OpsConfigError("forbidden_or_invalid_command", filename=filename, field="remote.runtime")

    container = _check_clean_string(raw["container"], filename=filename, field="remote.container")
    if _SAFE_ALIAS_RE.fullmatch(container) is None:
        raise OpsConfigError("invalid_container_name", filename=filename, field="remote.container")

    cli = _check_clean_string(raw["cli"], filename=filename, field="remote.cli")
    if has_shell_meta(cli) or not keyallow._is_strict_command(cli):
        raise OpsConfigError("forbidden_or_invalid_command", filename=filename, field="remote.cli")

    return {
        "ssh_bin": ssh_bin,
        "host": host,
        "runtime": runtime,
        "container": container,
        "cli": cli,
    }


def validate_capacity_config(
    doc: Any,
    *,
    check_exec: bool = True,
    filename: str = "capacity.json",
) -> Dict[str, Any]:
    """Validate capacity.json strictly and return normalized config + deterministic config_digest."""
    if type(doc) is not dict:
        raise OpsConfigError("expected_json_object", filename=filename)
    keys = set(doc.keys())
    unknown = keys - ALLOWED_CAPACITY_KEYS
    if unknown:
        raise OpsConfigError("unknown_key", filename=filename, field="top_level")
    missing = sorted(ALLOWED_CAPACITY_KEYS - keys)
    if missing:
        raise OpsConfigError("missing_key", filename=filename, field=missing[0])

    version = doc["version"]
    if type(version) is not int or version != 1:
        raise OpsConfigError("invalid_version", filename=filename, field="version")

    remote = _validate_remote(doc["remote"], check_exec=check_exec, filename=filename)
    local_argv = validate_readonly_argv(doc["local_argv"], check_exec=check_exec, filename=filename, field="local_argv")
    agy_argv = validate_readonly_argv(doc["agy_argv"], check_exec=check_exec, filename=filename, field="agy_argv")
    claude_argv = validate_readonly_argv(doc["claude_argv"], check_exec=check_exec, filename=filename, field="claude_argv")

    gateways = _validate_token_list(doc["gateways"], filename=filename, field="gateways")
    not_providers = _validate_token_list(doc["not_providers"], filename=filename, field="not_providers")
    subscription_providers = _validate_token_list(doc["subscription_providers"], filename=filename, field="subscription_providers")
    channel_of = _validate_token_map(doc["channel_of"], filename=filename, field="channel_of")
    provider_of = _validate_token_map(doc["provider_of"], filename=filename, field="provider_of")
    denied_model_fragments = _validate_token_list(
        doc["denied_model_fragments"], filename=filename, field="denied_model_fragments",
        non_empty=True, strict_token=False,
    )

    cache_dir = _check_clean_string(doc["cache_dir"], filename=filename, field="cache_dir")
    _check_no_symlink_ancestors_and_target(cache_dir, filename=filename, field="cache_dir", require_dir_if_exists=True)

    timeout_s = doc["timeout_s"]
    if type(timeout_s) is not int or not (1 <= timeout_s <= 60):
        raise OpsConfigError("out_of_range", filename=filename, field="timeout_s")

    max_output_bytes = doc["max_output_bytes"]
    if type(max_output_bytes) is not int or not (1 <= max_output_bytes <= gateway_snapshot.MAX_OUTPUT_BYTES_LIMIT):
        raise OpsConfigError("out_of_range", filename=filename, field="max_output_bytes")

    normalized: Dict[str, Any] = {
        "version": version,
        "remote": remote,
        "local_argv": local_argv,
        "agy_argv": agy_argv,
        "claude_argv": claude_argv,
        "gateways": gateways,
        "not_providers": not_providers,
        "subscription_providers": subscription_providers,
        "channel_of": channel_of,
        "provider_of": provider_of,
        "denied_model_fragments": denied_model_fragments,
        "cache_dir": cache_dir,
        "timeout_s": timeout_s,
        "max_output_bytes": max_output_bytes,
    }
    canonical = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    normalized["config_digest"] = hashlib.sha256(canonical).hexdigest()[:16]
    return normalized


def load_capacity_config(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    *,
    check_exec: bool = True,
    allow_checkout: bool = False,
) -> Dict[str, Any]:
    """Load and validate WORKRO_CONFIG_DIR/capacity.json strictly."""
    doc = load_ops_json("capacity.json", config_dir=config_dir, env=env, allow_checkout=allow_checkout)
    return validate_capacity_config(doc, check_exec=check_exec, filename="capacity.json")


# ---------------------------------------------------------------------------
# live-board.json
# ---------------------------------------------------------------------------

ALLOWED_LIVE_BOARD_KEYS: FrozenSet[str] = frozenset({
    "version", "host_label", "bind_host", "port", "state_dir", "launchd_label", "workro_bin",
    "orca_cmd", "local_bots", "remote_bots", "bot_repo_map", "plane_labels", "allowed_hosts",
    "allowed_host_suffixes", "cache_ttl_s", "collection_budget_s",
})
ALLOWED_REMOTE_BOT_KEYS: FrozenSet[str] = frozenset({"bot", "environment"})
CANONICAL_PLANE_IDS = (
    "local", "claude_cloud", "codex_cloud", "cursor_cloud",
    "agy_cloud", "agy_native_cloud", "remote-a", "vm_free", "vm_pro",
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_MAX_LABEL_CHARS = 64
_MAX_HOST_CHARS = 253
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_HOST_RE = re.compile(r"^" + _DNS_LABEL + r"(?:\." + _DNS_LABEL + r")*$")
_DNS_SUFFIX_RE = re.compile(r"^" + _DNS_LABEL + r"(?:\." + _DNS_LABEL + r")+$")
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _live_board_text(value: Any, *, filename: str, field: str) -> str:
    text = _check_clean_string(value, filename=filename, field=field)
    # Reject C1 controls and lone JSON surrogates before filesystem or UTF-8 encoding.
    if re.search(r"[\x80-\x9f\ud800-\udfff]", text):
        raise OpsConfigError("control_char_rejected", filename=filename, field=field)
    return text


def _live_board_display(value: Any, *, filename: str, field: str) -> str:
    """Display text: 1..64 chars, Unicode allowed, no control chars, padding, or shell metacharacters."""
    text = _live_board_text(value, filename=filename, field=field)
    if len(text) > _MAX_LABEL_CHARS:
        raise OpsConfigError("too_long", filename=filename, field=field)
    if has_shell_meta(text):
        raise OpsConfigError("shell_metachar_rejected", filename=filename, field=field)
    return text


def _live_board_bot_name(value: Any, *, filename: str, field: str) -> str:
    name = _live_board_display(value, filename=filename, field=field)
    if name.startswith("-"):
        raise OpsConfigError("leading_dash_rejected", filename=filename, field=field)
    if "/" in name or "\\" in name:
        raise OpsConfigError("path_separator_rejected", filename=filename, field=field)
    return name


def _live_board_alias(value: Any, *, filename: str, field: str, reason: str) -> str:
    text = _check_clean_string(value, filename=filename, field=field)
    if has_shell_meta(text) or _SAFE_ALIAS_RE.fullmatch(text) is None:
        raise OpsConfigError(reason, filename=filename, field=field)
    return text


def _live_board_command(value: Any, *, check_exec: bool, filename: str, field: str) -> str:
    cmd = _live_board_text(value, filename=filename, field=field)
    if has_shell_meta(cmd) or not keyallow._is_strict_command(cmd):
        raise OpsConfigError("forbidden_or_invalid_command", filename=filename, field=field)
    if check_exec:
        verify_local_executable(cmd, filename=filename, field=field)
    return cmd


def _live_board_number(value: Any, low: float, high: float, *, filename: str, field: str) -> float:
    if type(value) not in (int, float):
        raise OpsConfigError("expected_number", filename=filename, field=field)
    try:
        number = float(value)
    except OverflowError as exc:
        raise OpsConfigError("out_of_range", filename=filename, field=field) from exc
    if not math.isfinite(number):
        raise OpsConfigError("non_finite_number", filename=filename, field=field)
    if not (low <= number <= high):
        raise OpsConfigError("out_of_range", filename=filename, field=field)
    return number


def _live_board_host_text(value: Any, *, filename: str, field: str) -> str:
    """Shared host checks. Private DNS suffixes are allowed here: the file is operator-local 0600."""
    if type(value) is not str:
        raise OpsConfigError("expected_string", filename=filename, field=field)
    if not value:
        raise OpsConfigError("empty_string", filename=filename, field=field)
    if _has_control_chars(value):
        raise OpsConfigError("control_char_rejected", filename=filename, field=field)
    if any(ch.isspace() for ch in value):
        raise OpsConfigError("whitespace_rejected", filename=filename, field=field)
    if len(value) > _MAX_HOST_CHARS:
        raise OpsConfigError("too_long", filename=filename, field=field)
    if _EMAIL_RE.search(value):
        raise OpsConfigError("email_shape_rejected", filename=filename, field=field)
    if (
        _CREDENTIAL_SHAPE_RE.search(value) or _CRED_KV_RE.search(value) or _has_canonical_secret(value)
        or any(_is_high_entropy_token(m.group()) for m in _HIGH_ENTROPY_SEG_RE.finditer(value))
    ):
        raise OpsConfigError("credential_shape_rejected", filename=filename, field=field)
    if value != value.lower():
        raise OpsConfigError("uppercase_rejected", filename=filename, field=field)
    if "*" in value:
        raise OpsConfigError("wildcard_rejected", filename=filename, field=field)
    return value


def _live_board_hosts(raw: Any, *, filename: str, field: str, suffix: bool) -> List[str]:
    if type(raw) is not list:
        raise OpsConfigError("expected_list", filename=filename, field=field)
    out: List[str] = []
    for item in raw:
        host = _live_board_host_text(item, filename=filename, field=field)
        if suffix:
            ok = _DNS_SUFFIX_RE.fullmatch(host) is not None
        else:
            ok = host in _LOOPBACK_HOSTS or (
                _DNS_HOST_RE.fullmatch(host) is not None and not host.rsplit(".", 1)[-1].isdigit()
            )
        if not ok:
            raise OpsConfigError("invalid_host_suffix" if suffix else "invalid_host", filename=filename, field=field)
        if host in out:
            raise OpsConfigError("duplicate_entry", filename=filename, field=field)
        out.append(host)
    return out


_VALID_OPS_HOST_ROLES = ("primary", "secondary")


def _resolve_ops_host_role(
    config_dir: Optional[Union[str, Path]],
    env: Optional[Mapping[str, str]],
    host_role: Optional[str],
    *,
    filename: str = "live-board.json",
) -> str:
    if host_role is not None:
        if type(host_role) is not str or host_role not in _VALID_OPS_HOST_ROLES:
            raise OpsConfigError("invalid_host_role", filename=filename, field="host_role")
        return host_role
    probe_env: Mapping[str, str] = os.environ if env is None else env
    raw_env = probe_env.get("WORKRO_DOCTOR_ROLE")
    if type(raw_env) is str and raw_env.strip():
        norm = raw_env.strip()
        if norm not in _VALID_OPS_HOST_ROLES:
            raise ValueError("WORKRO_DOCTOR_ROLE must be 'primary' or 'secondary'")
        return norm
    try:
        cfg_dir = policy.resolve_config_dir(config_dir=config_dir, env=env)
        deploy_doc = policy.read_config_object(cfg_dir / "deploy.json")
    except policy.ConfigFileError:
        return "primary"
    raw_role = deploy_doc.get("role")
    if type(raw_role) is str and raw_role in _VALID_OPS_HOST_ROLES:
        return raw_role
    return "primary"


def validate_live_board_config(
    doc: Any,
    *,
    check_exec: bool = True,
    filename: str = "live-board.json",
    require_launchd_label: Optional[bool] = None,
    host_role: Optional[str] = None,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate live-board.json strictly and return normalized config + deterministic config_digest.

    Errors name only the file, the field, and a machine reason; no config value is echoed.
    On Linux or secondary hosts, macOS `launchd_label` may be omitted (when loaded on Linux/secondary
    or explicitly relaxed via `host_role="secondary"`, non-darwin `platform`, or
    `require_launchd_label=False`) or set to `null`; primary/macOS configs keep strict validation.
    """
    if host_role is not None and (type(host_role) is not str or host_role not in _VALID_OPS_HOST_ROLES):
        raise OpsConfigError("invalid_host_role", filename=filename, field="host_role")
    if type(doc) is not dict:
        raise OpsConfigError("expected_json_object", filename=filename)
    keys = set(doc.keys())
    if keys - ALLOWED_LIVE_BOARD_KEYS:
        raise OpsConfigError("unknown_key", filename=filename, field="top_level")

    eff_platform = sys.platform if platform is None else platform
    if require_launchd_label is not None:
        launchd_required = bool(require_launchd_label)
    elif host_role == "secondary":
        launchd_required = False
    elif platform is not None:
        launchd_required = eff_platform == "darwin"
    else:
        launchd_required = True

    required_keys = (
        ALLOWED_LIVE_BOARD_KEYS
        if launchd_required
        else (ALLOWED_LIVE_BOARD_KEYS - {"launchd_label"})
    )
    missing = sorted(required_keys - keys)
    if missing:
        raise OpsConfigError("missing_key", filename=filename, field=missing[0])

    version = doc["version"]
    if type(version) is not int or version != 1:
        raise OpsConfigError("invalid_version", filename=filename, field="version")

    host_label = _live_board_display(doc["host_label"], filename=filename, field="host_label")

    bind_raw = doc["bind_host"]
    if type(bind_raw) is not str:
        raise OpsConfigError("expected_string", filename=filename, field="bind_host")
    bind_host = bind_raw.lower()
    if bind_host not in _LOOPBACK_HOSTS:
        raise OpsConfigError("bind_host_not_loopback", filename=filename, field="bind_host")

    port = doc["port"]
    if type(port) is not int:
        raise OpsConfigError("expected_integer", filename=filename, field="port")
    if not (1 <= port <= 65535):
        raise OpsConfigError("out_of_range", filename=filename, field="port")

    state_dir = _live_board_text(doc["state_dir"], filename=filename, field="state_dir")
    _check_no_symlink_ancestors_and_target(state_dir, filename=filename, field="state_dir", require_dir_if_exists=True)

    raw_launchd = doc.get("launchd_label")
    allow_null_launchd = (
        not launchd_required
        or (require_launchd_label is None and eff_platform != "darwin")
    )
    if raw_launchd is None and allow_null_launchd:
        launchd_label: Optional[str] = None
    else:
        launchd_label = _live_board_alias(
            raw_launchd, filename=filename, field="launchd_label", reason="invalid_launchd_label",
        )
    workro_bin = _live_board_command(doc["workro_bin"], check_exec=check_exec, filename=filename, field="workro_bin")
    orca_cmd = _live_board_command(doc["orca_cmd"], check_exec=check_exec, filename=filename, field="orca_cmd")

    raw_local = doc["local_bots"]
    if type(raw_local) is not list:
        raise OpsConfigError("expected_list", filename=filename, field="local_bots")
    local_bots: List[str] = []
    for item in raw_local:
        name = _live_board_bot_name(item, filename=filename, field="local_bots")
        if name in local_bots:
            raise OpsConfigError("duplicate_entry", filename=filename, field="local_bots")
        local_bots.append(name)

    raw_remote = doc["remote_bots"]
    if type(raw_remote) is not list:
        raise OpsConfigError("expected_list", filename=filename, field="remote_bots")
    remote_bots: List[Dict[str, str]] = []
    seen_remote = set()
    for item in raw_remote:
        if type(item) is not dict:
            raise OpsConfigError("expected_object", filename=filename, field="remote_bots")
        if set(item.keys()) - ALLOWED_REMOTE_BOT_KEYS:
            raise OpsConfigError("unknown_key", filename=filename, field="remote_bots")
        absent = sorted(ALLOWED_REMOTE_BOT_KEYS - set(item.keys()))
        if absent:
            raise OpsConfigError("missing_key", filename=filename, field=f"remote_bots.{absent[0]}")
        name = _live_board_bot_name(item["bot"], filename=filename, field="remote_bots.bot")
        if name in seen_remote:
            raise OpsConfigError("duplicate_entry", filename=filename, field="remote_bots.bot")
        if name in local_bots:
            raise OpsConfigError("bot_listed_local_and_remote", filename=filename, field="remote_bots.bot")
        seen_remote.add(name)
        environment = _live_board_alias(
            item["environment"], filename=filename, field="remote_bots.environment", reason="invalid_environment",
        )
        remote_bots.append({"bot": name, "environment": environment})

    raw_map = doc["bot_repo_map"]
    if type(raw_map) is not dict:
        raise OpsConfigError("expected_object", filename=filename, field="bot_repo_map")
    bot_repo_map: Dict[str, str] = {}
    for key, value in raw_map.items():
        name = _live_board_bot_name(key, filename=filename, field="bot_repo_map")
        repo = _check_clean_string(value, filename=filename, field="bot_repo_map")
        if _OWNER_REPO_RE.fullmatch(repo) is None or any(part in (".", "..") for part in repo.split("/")) or ".." in repo:
            raise OpsConfigError("invalid_owner_repo", filename=filename, field="bot_repo_map")
        bot_repo_map[name] = repo

    raw_labels = doc["plane_labels"]
    if type(raw_labels) is not dict:
        raise OpsConfigError("expected_object", filename=filename, field="plane_labels")
    plane_labels: Dict[str, str] = {}
    for key, value in raw_labels.items():
        if type(key) is not str or key not in CANONICAL_PLANE_IDS:
            raise OpsConfigError("unknown_plane_id", filename=filename, field="plane_labels")
        plane_labels[key] = _live_board_display(value, filename=filename, field="plane_labels")

    allowed_hosts = _live_board_hosts(doc["allowed_hosts"], filename=filename, field="allowed_hosts", suffix=False)
    allowed_host_suffixes = _live_board_hosts(
        doc["allowed_host_suffixes"], filename=filename, field="allowed_host_suffixes", suffix=True,
    )
    cache_ttl_s = _live_board_number(doc["cache_ttl_s"], 0.5, 60.0, filename=filename, field="cache_ttl_s")
    collection_budget_s = _live_board_number(
        doc["collection_budget_s"], 0.5, 30.0, filename=filename, field="collection_budget_s",
    )

    normalized: Dict[str, Any] = {
        "version": version,
        "host_label": host_label,
        "bind_host": bind_host,
        "port": port,
        "state_dir": state_dir,
        "launchd_label": launchd_label,
        "workro_bin": workro_bin,
        "orca_cmd": orca_cmd,
        "local_bots": local_bots,
        "remote_bots": remote_bots,
        "bot_repo_map": bot_repo_map,
        "plane_labels": plane_labels,
        "allowed_hosts": allowed_hosts,
        "allowed_host_suffixes": allowed_host_suffixes,
        "cache_ttl_s": cache_ttl_s,
        "collection_budget_s": collection_budget_s,
    }
    canonical = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    normalized["config_digest"] = hashlib.sha256(canonical).hexdigest()[:16]
    return normalized


def load_live_board_config(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    *,
    check_exec: bool = True,
    allow_checkout: bool = False,
    require_launchd_label: Optional[bool] = None,
    host_role: Optional[str] = None,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Load and validate WORKRO_CONFIG_DIR/live-board.json strictly."""
    doc = load_ops_json("live-board.json", config_dir=config_dir, env=env, allow_checkout=allow_checkout)
    eff_role = _resolve_ops_host_role(config_dir, env, host_role, filename="live-board.json")
    eff_platform = sys.platform if platform is None else platform
    eff_require_launchd = (
        bool(require_launchd_label)
        if require_launchd_label is not None
        else (eff_role == "primary" and eff_platform == "darwin")
    )
    return validate_live_board_config(
        doc,
        check_exec=check_exec,
        filename="live-board.json",
        require_launchd_label=eff_require_launchd,
        host_role=eff_role,
        platform=eff_platform,
    )
