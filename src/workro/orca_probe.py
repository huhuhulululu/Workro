"""Shared Orca local dispatch contract definition and fail-closed runtime probe.

Single source of truth for Orca's local worker-start / worker-release CLI
contract, valid Orca agent names, pre-submit refusal error codes, and the
stdout ``key=value`` acceptance receipt format. Imported by both
``workro.exec_local`` and fake Orca entries in tests so adapter and test
fixtures cannot silently drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

WORKER_START_SUBCOMMAND: Tuple[str, str] = ("orchestration", "worker-start")
WORKER_RELEASE_SUBCOMMAND: Tuple[str, str] = ("orchestration", "worker-release")
WORKER_SHOW_SUBCOMMAND: Tuple[str, str] = ("orchestration", "worker-show")
WORKTREE_CREATE_SUBCOMMAND: Tuple[str, str] = ("worktree", "create")
WORKTREE_RM_SUBCOMMAND: Tuple[str, str] = ("worktree", "rm")
REPO_LIST_SUBCOMMAND: Tuple[str, str] = ("repo", "list")
ACCOUNT_LIST_SUBCOMMAND: Tuple[str, str] = ("account", "list")
ACCOUNT_SELECT_SUBCOMMAND: Tuple[str, str] = ("account", "select")

_DISALLOWED_OAUTH_ACCOUNTS: FrozenSet[str] = frozenset({"system", "codex-system-default"})

LOCAL_ENVIRONMENT = "local"
DEFAULT_WORKTREE_MODE = "new-top-level"
VALID_WORKTREE_MODES: FrozenSet[str] = frozenset({"new-top-level", "new-child"})

REQUIRED_WORKER_START_FLAGS: Tuple[str, ...] = (
    "--environment",
    "--worktree",
    "--base-branch",
    "--repo",
    "--agent",
    "--model",
    "--spec-file",
)
OPTIONAL_WORKER_START_FLAGS: Tuple[str, ...] = ("--item",)
EFFORT_FLAG = "--effort"
# Canonical routed reasoning-effort tokens (mirrors exec_local_model.VALID_EFFORTS).
VALID_WORKER_EFFORTS: FrozenSet[str] = frozenset({"low", "medium", "high", "xhigh"})
ALL_WORKER_START_FLAGS: FrozenSet[str] = frozenset(
    REQUIRED_WORKER_START_FLAGS + OPTIONAL_WORKER_START_FLAGS
)
REQUIRED_WORKER_RELEASE_FLAGS: Tuple[str, ...] = ("--dispatch",)

# Authoritative Orca --agent names enabled by the dispatch contract.
VALID_ORCA_AGENTS: FrozenSet[str] = frozenset({
    "codex",
    "cursor",
    "antigravity",
    "claude",
    "grok",
    "opencode",
})

# Core Orca agents verified by default when probing a host that does not
# explicitly configure optional agents (such as "opencode").
DEFAULT_REQUIRED_ORCA_AGENTS: Tuple[str, ...] = (
    "antigravity",
    "claude",
    "codex",
    "cursor",
    "grok",
)

# Pre-submit refusal codes returned by Orca before any dispatchId exists.
PRE_SUBMIT_ERROR_CODES: FrozenSet[str] = frozenset({
    "selector_not_found",
    "selector_ambiguous",
    "agent_unconfigured",
    "invalid_argument",
    "invalid_arguments",
    "invalid_selector",
    "invalid_request",
    "invalid_model",
    "invalid_worktree",
    "invalid_agent",
    "unsupported_option",
    "unknown_flag",
    "missing_required_arg",
    "validation_error",
    "repo_not_found",
    "worktree_not_found",
})

RECEIPT_KEYS: Tuple[str, ...] = (
    "dispatchId",
    "taskId",
    "runId",
    "state",
    "agent",
    "model",
    "terminal",
    "workspace",
)

REPO_SELECTOR_PREFIX = "id:"

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_DISPATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_REMOTE_REPO_NAME_SELECTOR_RE = re.compile(r"^name:[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_ENVIRONMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BASE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_KV_START_RE = re.compile(r"(?:^|\s)([A-Za-z][A-Za-z0-9_]*)=")
_MAX_WORKTREE_CREATE_JSON_BYTES = 1024 * 1024
_PRECREATED_WORKTREE_DIR = "orca-worktrees"
_PRECREATED_WORKTREE_MAX_BYTES = 8192
_OPEN_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_OPEN_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_UNSET: Any = object()


def _is_canonical_str(val: Any) -> bool:
    return (
        isinstance(val, str)
        and bool(val)
        and val == val.strip()
        and _CONTROL_CHAR_RE.search(val) is None
    )


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def is_valid_dispatch_id(raw: Any) -> bool:
    return _is_canonical_str(raw) and bool(_DISPATCH_ID_RE.match(raw))


def is_valid_orca_agent(agent: Any) -> bool:
    return _is_canonical_str(agent) and agent in VALID_ORCA_AGENTS


def is_valid_base_sha(raw: Any) -> bool:
    """Validate a full lowercase 40-hex Git commit SHA for `--base-branch` pinning."""
    return _is_canonical_str(raw) and bool(_BASE_SHA_RE.fullmatch(raw))


def extract_repo_project_id(selector: Any) -> Optional[str]:
    """Extract `<id>` from an authoritative `id:<Orca project id>` selector."""
    if not _is_canonical_str(selector):
        return None
    if not selector.startswith(REPO_SELECTOR_PREFIX):
        return None
    project_id = selector[len(REPO_SELECTOR_PREFIX):]
    if not project_id or ".." in project_id or any(ch.isspace() for ch in project_id):
        return None
    if not _PROJECT_ID_RE.match(project_id):
        return None
    return project_id


def is_valid_repo_selector(selector: Any) -> bool:
    return extract_repo_project_id(selector) is not None


def _is_valid_worktree_environment(environment: Any) -> bool:
    return (
        _is_canonical_str(environment)
        and ".." not in environment
        and not environment.startswith("-")
        and not any(ch.isspace() for ch in environment)
        and bool(_ENVIRONMENT_RE.fullmatch(environment))
    )


def _is_valid_worktree_name(name: Any) -> bool:
    return (
        _is_canonical_str(name)
        and ".." not in name
        and not name.startswith("-")
        and bool(_WORKTREE_NAME_RE.fullmatch(name))
    )


def is_valid_worktree_id(raw: Any) -> bool:
    """Validate an Orca worktree id such as ``<repoId>::<abs_path>`` or a safe token id."""
    if not _is_canonical_str(raw) or len(raw) > 1024:
        return False
    if raw.startswith("-") or "\\" in raw:
        return False
    if "::" in raw:
        repo_id, path_part = raw.split("::", 1)
        if not _is_canonical_str(repo_id) or any(ch.isspace() for ch in repo_id) or ".." in repo_id:
            return False
        if (
            not _is_canonical_str(path_part)
            or not os.path.isabs(path_part)
            or any(seg == ".." for seg in path_part.split("/"))
        ):
            return False
        return True
    if any(ch.isspace() for ch in raw) or ".." in raw or "/" in raw:
        return False
    return True


def is_valid_existing_worktree_selector(val: Any) -> bool:
    """Validate an existing Orca worktree selector ``id:<worktree_id>`` (no control/leading whitespace)."""
    if not _is_canonical_str(val) or not val.startswith(REPO_SELECTOR_PREFIX):
        return False
    body = val[len(REPO_SELECTOR_PREFIX):]
    if not body or body[0].isspace():
        return False
    return is_valid_worktree_id(body)


def build_opencode_worktree_name(
    task_id: str,
    node_id: str,
    attempt_id: int,
    *,
    prefix: str = "workro-oc",
) -> str:
    """Build a deterministic, safe worktree name for pre-created OpenCode worktrees."""
    if not _is_canonical_str(prefix) or not _is_valid_worktree_name(prefix):
        raise ValueError(f"invalid worktree name prefix: {prefix!r}")
    if not _is_canonical_str(task_id) or not _is_canonical_str(node_id):
        raise ValueError("task_id and node_id must be canonical non-empty strings")
    if not _is_strict_int(attempt_id) or attempt_id < 1:
        raise ValueError(f"attempt_id must be a positive integer: {attempt_id!r}")
    digest = hashlib.sha256(
        json.dumps([task_id, node_id, attempt_id], ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:10]
    name = f"{prefix}-{digest}-a{attempt_id}"
    if not _is_valid_worktree_name(name):
        raise ValueError(f"invalid generated worktree name: {name!r}")
    return name


def build_worktree_create_argv(
    orca_cmd: str,
    *,
    environment: str,
    name: str,
    repo_selector: str,
    base_sha: str,
) -> List[str]:
    """Build exact contract argv for ``orca worktree create ... --setup skip --json``."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not _is_valid_worktree_environment(environment):
        raise ValueError(f"invalid Orca environment: {environment!r}")
    if not _is_valid_worktree_name(name):
        raise ValueError(f"invalid worktree name: {name!r}")
    repo_ok = is_valid_repo_selector(repo_selector) or (
        environment != LOCAL_ENVIRONMENT
        and _is_canonical_str(repo_selector)
        and ".." not in repo_selector
        and "//" not in repo_selector
        and bool(_REMOTE_REPO_NAME_SELECTOR_RE.fullmatch(repo_selector))
    )
    if not repo_ok:
        raise ValueError(f"invalid repo_selector: {repo_selector!r}")
    if not is_valid_base_sha(base_sha):
        raise ValueError(f"base_sha must be a lowercase 40-hex commit SHA: {base_sha!r}")
    return [
        orca_cmd,
        *WORKTREE_CREATE_SUBCOMMAND,
        "--environment",
        environment,
        "--name",
        name,
        "--repo",
        repo_selector,
        "--base-branch",
        base_sha,
        "--setup",
        "skip",
        "--json",
    ]


def extract_worktree_id_best_effort(stdout: str) -> Optional[str]:
    """Extract a validated ``worktree.id`` from ``orca worktree create --json`` even if ``path`` is missing/invalid."""
    if not isinstance(stdout, str) or not stdout.strip():
        return None
    if len(stdout.encode("utf-8", errors="replace")) > _MAX_WORKTREE_CREATE_JSON_BYTES:
        return None
    try:
        doc = json.loads(stdout.strip())
    except (ValueError, TypeError, RecursionError, MemoryError):
        return None
    if type(doc) is not dict or doc.get("ok") is False:
        return None
    result = doc.get("result")
    if type(result) is not dict:
        return None
    wt = result.get("worktree")
    if type(wt) is not dict:
        return None
    wt_id = wt.get("id")
    return wt_id if is_valid_worktree_id(wt_id) else None


def parse_worktree_create_result(stdout: str) -> Optional[Dict[str, str]]:
    """Parse ``orca worktree create --json`` fail-closed and return ``{"id": ..., "path": ...}``."""
    if not isinstance(stdout, str) or not stdout.strip():
        return None
    if len(stdout.encode("utf-8", errors="replace")) > _MAX_WORKTREE_CREATE_JSON_BYTES:
        return None
    try:
        doc = json.loads(stdout.strip())
    except (ValueError, TypeError, RecursionError, MemoryError):
        return None
    if type(doc) is not dict or doc.get("ok") is not True:
        return None
    result = doc.get("result")
    if type(result) is not dict:
        return None
    wt = result.get("worktree")
    if type(wt) is not dict:
        return None
    wt_id = wt.get("id")
    wt_path = wt.get("path")
    if not is_valid_worktree_id(wt_id):
        return None
    if parse_workspace_path(wt_path) is None:
        return None
    return {"id": wt_id, "path": wt_path}


_WORKTREE_ALREADY_GONE_CODES: FrozenSet[str] = frozenset({
    "worktree_not_found",
    "selector_not_found",
})
_WORKTREE_ALREADY_GONE_RE = re.compile(
    r"(?i)\b(?:worktree\s+(?:[^\s\n]{1,128}\s+)?(?:(?:was|is)\s+)?(?:not\s+found|does\s+not\s+exist|already\s+(?:removed|deleted))|"
    r"(?:no\s+such|unknown)\s+worktree|"
    r"not\s+a\s+working\s+tree)\b"
)


def _json_worktree_error_indicates_gone(text: str) -> Optional[bool]:
    """Inspect a JSON payload for ``ok: false`` and whether its error explicitly reports the worktree is gone."""
    stripped = text.strip()
    if not stripped or len(stripped.encode("utf-8", errors="replace")) > _MAX_WORKTREE_CREATE_JSON_BYTES:
        return None
    try:
        doc = json.loads(stripped)
    except (ValueError, TypeError, RecursionError, MemoryError):
        return None
    if type(doc) is not dict:
        return None
    if doc.get("ok") is True:
        return None
    err_obj = doc.get("error")
    code = (
        err_obj.get("code")
        if isinstance(err_obj, Mapping)
        else (err_obj if isinstance(err_obj, str) else doc.get("code"))
    )
    if isinstance(code, str) and code.strip().lower() in _WORKTREE_ALREADY_GONE_CODES:
        return True
    msg = (
        err_obj.get("message")
        if isinstance(err_obj, Mapping)
        else (err_obj if isinstance(err_obj, str) else doc.get("message"))
    )
    if isinstance(msg, str) and _WORKTREE_ALREADY_GONE_RE.search(msg):
        return True
    return False if doc.get("ok") is False else None


def is_worktree_rm_confirmed(
    returncode: Optional[int],
    stdout: str = "",
    stderr: str = "",
    run_err: Optional[str] = None,
) -> bool:
    """Return True iff ``orca worktree rm`` confirmed removal or explicitly indicated the worktree is already gone."""
    if run_err is not None or not _is_strict_int(returncode):
        return False
    out_text = stdout if isinstance(stdout, str) else ""
    err_text = stderr if isinstance(stderr, str) else ""
    if returncode == 0:
        json_gone = _json_worktree_error_indicates_gone(out_text)
        if json_gone is not None:
            return json_gone or bool(_WORKTREE_ALREADY_GONE_RE.search(err_text))
        return True
    for text in (out_text, err_text):
        if _json_worktree_error_indicates_gone(text) is True:
            return True
    return bool(_WORKTREE_ALREADY_GONE_RE.search(f"{out_text}\n{err_text}"))


def build_worktree_rm_argv(
    orca_cmd: str,
    *,
    environment: str,
    worktree_selector: str,
) -> List[str]:
    """Build exact contract argv for ``orca worktree rm ... --force --delete-branch``."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not _is_valid_worktree_environment(environment):
        raise ValueError(f"invalid Orca environment: {environment!r}")
    if not is_valid_existing_worktree_selector(worktree_selector):
        raise ValueError(f"invalid existing worktree selector: {worktree_selector!r}")
    return [
        orca_cmd,
        *WORKTREE_RM_SUBCOMMAND,
        "--environment",
        environment,
        "--worktree",
        worktree_selector,
        "--force",
        "--delete-branch",
    ]


def _precreated_worktree_record_path(state_dir: str, environment: str, dispatch_id: str) -> Optional[str]:
    if (
        not _is_canonical_str(state_dir)
        or not _is_valid_worktree_environment(environment)
        or not is_valid_dispatch_id(dispatch_id)
    ):
        return None
    key = hashlib.sha256(f"{environment}:{dispatch_id}".encode("utf-8")).hexdigest()[:24]
    state_real = os.path.realpath(state_dir)
    dest = os.path.join(state_real, _PRECREATED_WORKTREE_DIR, f"{key}.json")
    if not dest.startswith(state_real + os.sep):
        return None
    return dest


def register_precreated_worktree(
    state_dir: str,
    environment: str,
    dispatch_id: str,
    worktree_id: str,
) -> bool:
    """Persist ``(environment, dispatch_id) -> worktree_id`` safely under ``state_dir``."""
    if not is_valid_worktree_id(worktree_id):
        return False
    dest = _precreated_worktree_record_path(state_dir, environment, dispatch_id)
    if dest is None:
        return False
    payload = (
        json.dumps(
            {"environment": environment, "dispatch_id": dispatch_id, "worktree_id": worktree_id},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    parent = os.path.dirname(dest)
    base = os.path.basename(dest)
    fd = -1
    tmp_path = ""
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        parent_st = os.lstat(parent)
        if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
            return False
        try:
            dest_st = os.lstat(dest)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None and stat.S_ISLNK(dest_st.st_mode):
            return False

        pid = os.getpid()
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_NOFOLLOW
        for attempt in range(16):
            suffix = f"{pid}.{time.time_ns()}" if attempt == 0 else f"{pid}.{time.time_ns()}.{attempt}"
            candidate = os.path.join(parent, f".{base}.tmp.{suffix}")
            try:
                fd = os.open(candidate, open_flags, 0o600)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        else:
            return False

        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fchmod(fh.fileno(), 0o600)
            os.fsync(fh.fileno())

        try:
            dest_st = os.lstat(dest)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None and stat.S_ISLNK(dest_st.st_mode):
            raise OSError(errno.ELOOP, "symlink destination rejected", dest)
        os.replace(tmp_path, dest)
        tmp_path = ""
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return True


def load_precreated_worktree(state_dir: str, environment: str, dispatch_id: str) -> Optional[str]:
    """Load and validate a pre-created ``worktree_id`` recorded for ``(environment, dispatch_id)``."""
    dest = _precreated_worktree_record_path(state_dir, environment, dispatch_id)
    if dest is None:
        return None
    fd = -1
    try:
        parent_st = os.lstat(os.path.dirname(dest))
        if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
            return None
        fd = os.open(dest, os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _PRECREATED_WORKTREE_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(_PRECREATED_WORKTREE_MAX_BYTES + 1)
        if len(raw) > _PRECREATED_WORKTREE_MAX_BYTES:
            return None
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError, MemoryError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if type(doc) is not dict:
        return None
    if doc.get("environment") != environment or doc.get("dispatch_id") != dispatch_id:
        return None
    wt_id = doc.get("worktree_id")
    return wt_id if is_valid_worktree_id(wt_id) else None


def clear_precreated_worktree(state_dir: str, environment: str, dispatch_id: str) -> None:
    """Remove a pre-created worktree registry entry if present."""
    dest = _precreated_worktree_record_path(state_dir, environment, dispatch_id)
    if dest is None:
        return
    try:
        os.unlink(dest)
    except OSError:
        pass


def parse_workspace_path(raw_workspace: Any) -> Optional[str]:
    """Parse Orca receipt `workspace=<repo-id>::<abs path>` (or plain `<abs path>`) into an absolute path."""
    if not _is_canonical_str(raw_workspace):
        return None
    if "::" in raw_workspace:
        repo_id, path_part = raw_workspace.split("::", 1)
        if not _is_canonical_str(repo_id) or any(ch.isspace() for ch in repo_id):
            return None
        candidate = path_part
    else:
        candidate = raw_workspace
    if not _is_canonical_str(candidate) or not os.path.isabs(candidate) or "\\" in candidate:
        return None
    if any(seg == ".." for seg in candidate.split("/")):
        return None
    return candidate


def build_worker_start_help_argv(orca_cmd: str = "orca") -> List[str]:
    return [orca_cmd, *WORKER_START_SUBCOMMAND, "--help"]


def build_repo_list_argv(orca_cmd: str = "orca") -> List[str]:
    return [orca_cmd, *REPO_LIST_SUBCOMMAND, "--environment", LOCAL_ENVIRONMENT, "--json"]


def is_valid_worker_effort(effort: Any) -> bool:
    return isinstance(effort, str) and effort in VALID_WORKER_EFFORTS


def worker_start_effort_args(model: str, effort: Optional[str]) -> List[str]:
    """Return ``["--effort", effort]`` to place right after ``--model``.

    Empty when no effort is routed, or when the launch model already encodes
    the routed effort as a ``-<effort>`` suffix (argv stays as it was).
    Raises ValueError for a non-canonical effort token.
    """
    if effort is None:
        return []
    if not is_valid_worker_effort(effort):
        raise ValueError(f"invalid effort: {effort!r}")
    if isinstance(model, str) and model.endswith(f"-{effort}"):
        return []
    return [EFFORT_FLAG, effort]


def format_opencode_model(model: str) -> str:
    """Prefix 3-segment Magpie launch models with ``magpie/`` for OpenCode CLI."""
    parts = model.split("/")
    if len(parts) == 3 and all(parts) and parts[0] != "magpie":
        return f"magpie/{model}"
    return model


def build_worker_start_argv(
    orca_cmd: str,
    *,
    repo_selector: Any = _UNSET,
    agent: str,
    model: str,
    spec_file: str,
    base_sha: Any = _UNSET,
    worktree_mode: Any = _UNSET,
    existing_worktree: Optional[str] = None,
    item: Optional[int] = None,
    effort: Optional[str] = None,
) -> List[str]:
    """Build exact contract argv for `orca orchestration worker-start`."""
    if existing_worktree is None:
        missing = [
            name
            for name, val in (("repo_selector", repo_selector), ("base_sha", base_sha))
            if val is _UNSET
        ]
        if missing:
            quoted = ", ".join(repr(m) for m in missing)
            raise TypeError(
                f"build_worker_start_argv() missing required keyword-only argument: {quoted}"
            )
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not is_valid_orca_agent(agent):
        raise ValueError(f"invalid Orca agent: {agent!r}")
    if not _is_canonical_str(model) or any(ch.isspace() for ch in model):
        raise ValueError(f"invalid model: {model!r}")
    effort_args = worker_start_effort_args(model, effort)
    cli_model = format_opencode_model(model) if agent == "opencode" else model
    if not _is_canonical_str(spec_file) or not os.path.isabs(spec_file):
        raise ValueError(f"spec_file must be an absolute path: {spec_file!r}")
    if existing_worktree is not None:
        if (
            (worktree_mode is not _UNSET and worktree_mode is not None)
            or (repo_selector is not _UNSET and repo_selector is not None)
            or (base_sha is not _UNSET and base_sha is not None)
        ):
            raise ValueError(
                "existing_worktree is mutually exclusive with worktree_mode, repo_selector, and base_sha"
            )
        if not is_valid_existing_worktree_selector(existing_worktree):
            raise ValueError(f"invalid existing_worktree selector: {existing_worktree!r}")
        argv = [
            orca_cmd,
            *WORKER_START_SUBCOMMAND,
            "--environment",
            LOCAL_ENVIRONMENT,
            "--worktree",
            existing_worktree,
            "--agent",
            agent,
            "--model",
            cli_model,
            *effort_args,
            "--spec-file",
            spec_file,
        ]
    else:
        if agent == "opencode":
            raise ValueError("opencode with model requires existing_worktree selector")
        eff_worktree_mode = DEFAULT_WORKTREE_MODE if worktree_mode is _UNSET else worktree_mode
        if eff_worktree_mode not in VALID_WORKTREE_MODES:
            raise ValueError(f"invalid worktree mode: {eff_worktree_mode!r}")
        if not is_valid_base_sha(base_sha):
            raise ValueError(f"base_sha must be a lowercase 40-hex commit SHA: {base_sha!r}")
        if not is_valid_repo_selector(repo_selector):
            raise ValueError(f"repo_selector must use id:<project_id> format: {repo_selector!r}")
        assert isinstance(base_sha, str) and isinstance(repo_selector, str)
        argv = [
            orca_cmd,
            *WORKER_START_SUBCOMMAND,
            "--environment",
            LOCAL_ENVIRONMENT,
            "--worktree",
            eff_worktree_mode,
            "--base-branch",
            base_sha,
            "--repo",
            repo_selector,
            "--agent",
            agent,
            "--model",
            cli_model,
            *effort_args,
            "--spec-file",
            spec_file,
        ]
    if item is not None:
        if not _is_strict_int(item) or item < 1:
            raise ValueError(f"item must be a positive integer: {item!r}")
        argv.extend(["--item", str(item)])
    return argv


def build_worker_release_argv(orca_cmd: str, dispatch_id: str) -> List[str]:
    """Build exact contract argv for `orca orchestration worker-release`."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return [orca_cmd, *WORKER_RELEASE_SUBCOMMAND, "--environment", "local", "--dispatch", dispatch_id]


def build_account_list_argv(orca_cmd: str, *, agent: str = "codex") -> List[str]:
    """Build exact contract argv for `orca account list --agent <agent> --json`."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not is_valid_orca_agent(agent):
        raise ValueError(f"invalid Orca agent: {agent!r}")
    return [orca_cmd, *ACCOUNT_LIST_SUBCOMMAND, "--agent", agent, "--json"]


def build_account_select_argv(orca_cmd: str, *, agent: str, account: str) -> List[str]:
    """Build exact contract argv for `orca account select --agent <agent> --account <id> --json`."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not is_valid_orca_agent(agent):
        raise ValueError(f"invalid Orca agent: {agent!r}")
    if not _is_canonical_str(account) or any(ch.isspace() for ch in account):
        raise ValueError("account must be a canonical non-empty string without whitespace")
    if account.lower() in _DISALLOWED_OAUTH_ACCOUNTS:
        raise ValueError("disallowed system account for OAuth selection")
    return [orca_cmd, *ACCOUNT_SELECT_SUBCOMMAND, "--agent", agent, "--account", account, "--json"]


def build_worker_show_argv(orca_cmd: str, dispatch_id: str) -> List[str]:
    """Build exact contract argv for `orca orchestration worker-show`."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return [orca_cmd, *WORKER_SHOW_SUBCOMMAND, "--environment", LOCAL_ENVIRONMENT, "--dispatch", dispatch_id, "--json"]


def format_receipt_line(
    dispatch_id: str,
    *,
    task_id: str = "task_synth_0001",
    run_id: str = "run_synth_0001",
    state: str = "ready",
    agent: str = "codex",
    model: str = "gpt-5.4",
    terminal: str = "term_synth_0001",
    workspace: str = "proj_synth_0001::/tmp/wt-synth",
) -> str:
    """Format the authoritative single-line key=value acceptance receipt."""
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    fields = (
        ("dispatchId", dispatch_id),
        ("taskId", task_id),
        ("runId", run_id),
        ("state", state),
        ("agent", agent),
        ("model", model),
        ("terminal", terminal),
        ("workspace", workspace),
    )
    parts: List[str] = []
    for key, val in fields:
        if not _is_canonical_str(val) or any(ch.isspace() for ch in val):
            raise ValueError(f"invalid receipt field {key!r}: {val!r}")
        parts.append(f"{key}={val}")
    return " ".join(parts)


def parse_receipt_line(output: str) -> Optional[Dict[str, str]]:
    """Parse the authoritative stdout `key=value` receipt line containing `dispatchId=...`.

    Only a line carrying a canonical `dispatchId=<id>` token counts as submit
    proof. Returns the first line holding all ``RECEIPT_KEYS``; when no line is
    complete, the first valid line, which still proves a started worker. The dict
    always contains ``dispatchId``; ``None`` means no valid receipt line exists.
    """
    if not isinstance(output, str) or not output:
        return None
    first_valid: Optional[Dict[str, str]] = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "dispatchId=" not in line:
            continue
        matches = list(_KV_START_RE.finditer(line))
        if not matches or matches[0].start() != 0:
            continue
        parsed: Dict[str, str] = {}
        valid_line = True
        for idx, match in enumerate(matches):
            key = match.group(1)
            val_start = match.end()
            val_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
            raw_val = line[val_start:val_end]
            # Value immediately following `key=` must not start with whitespace.
            if not raw_val or raw_val[0].isspace():
                valid_line = False
                break
            val = raw_val.rstrip()
            if not val or _CONTROL_CHAR_RE.search(val) is not None:
                valid_line = False
                break
            parsed[key] = val
        if valid_line and "dispatchId" in parsed and is_valid_dispatch_id(parsed["dispatchId"]):
            if all(key in parsed for key in RECEIPT_KEYS):
                return parsed
            if first_valid is None:
                first_valid = parsed
    return first_valid


def build_fake_worker_start_help(
    *,
    flags: Sequence[str] = REQUIRED_WORKER_START_FLAGS + OPTIONAL_WORKER_START_FLAGS,
    agents: Sequence[str] = tuple(sorted(VALID_ORCA_AGENTS)),
) -> str:
    """Generate synthetic `orca orchestration worker-start --help` output from the contract."""
    flag_lines = "\n".join(f"  {flag} <value>" for flag in flags)
    agent_list = ", ".join(agents)
    return (
        "orca orchestration worker-start\n\n"
        "Options:\n"
        "  --help Show this help message\n"
        f"{flag_lines}\n\n"
        f"Notes:\n  --agent takes an Orca agent id: {agent_list}.\n"
    )


def build_fake_repo_list_json(repos: Sequence[Mapping[str, Any]]) -> str:
    """Generate synthetic `orca repo list --environment local --json` output."""
    return json.dumps({
        "id": "req_synth_repo_list",
        "ok": True,
        "result": {
            "repos": [dict(r) for r in repos],
            "repoIconIds": {},
        },
    })


def validate_worker_start_argv(
    argv: Sequence[str],
    *,
    orca_cmd: str = "orca",
) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """Validate an observed `worker-start` argv strictly against the contract.

    Returns ``(parsed_flags, None)`` on success or ``(None, error_code)`` on violation.
    """
    items = list(argv)
    if len(items) < 3 or items[0] != orca_cmd or tuple(items[1:3]) != WORKER_START_SUBCOMMAND:
        return None, "invalid_arguments"
    idx = 3
    parsed: Dict[str, str] = {}
    while idx < len(items):
        flag = items[idx]
        # --effort is contracted only in the slot right after --model's value.
        effort_slot = flag == EFFORT_FLAG and idx >= 5 and items[idx - 2] == "--model"
        if flag not in ALL_WORKER_START_FLAGS and not effort_slot:
            return None, "unknown_flag"
        if flag in parsed or idx + 1 >= len(items):
            return None, "invalid_arguments"
        parsed[flag] = items[idx + 1]
        idx += 2
    for req in ("--environment", "--worktree", "--agent", "--model", "--spec-file"):
        if req not in parsed:
            return None, "missing_required_arg"
    if parsed["--environment"] != LOCAL_ENVIRONMENT:
        return None, "invalid_arguments"
    worktree_val = parsed["--worktree"]
    if worktree_val in VALID_WORKTREE_MODES:
        for req in ("--base-branch", "--repo"):
            if req not in parsed:
                return None, "missing_required_arg"
        if not is_valid_base_sha(parsed["--base-branch"]):
            return None, "invalid_arguments"
        if not is_valid_repo_selector(parsed["--repo"]):
            return None, "invalid_selector"
        if parsed["--agent"] == "opencode":
            return None, "invalid_worktree"
    elif is_valid_existing_worktree_selector(worktree_val):
        if "--base-branch" in parsed or "--repo" in parsed:
            return None, "invalid_arguments"
    else:
        return None, "invalid_worktree"
    if not is_valid_orca_agent(parsed["--agent"]):
        return None, "agent_unconfigured"
    if not _is_canonical_str(parsed["--model"]):
        return None, "invalid_model"
    if not _is_canonical_str(parsed["--spec-file"]) or not os.path.isabs(parsed["--spec-file"]):
        return None, "invalid_arguments"
    if EFFORT_FLAG in parsed and not is_valid_worker_effort(parsed[EFFORT_FLAG]):
        return None, "invalid_arguments"
    if "--item" in parsed:
        if not parsed["--item"].isdigit() or int(parsed["--item"]) < 1:
            return None, "invalid_arguments"
    return parsed, None


@dataclass(frozen=True)
class ProbeResult:
    """Result of probing local Orca against the shared contract."""

    ok: bool
    missing_item: Optional[str] = None
    detail: str = ""
    checked_flags: Tuple[str, ...] = ()
    checked_agents: Tuple[str, ...] = ()
    checked_repos: Tuple[str, ...] = ()
    registered_repo_ids: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "missing_item": self.missing_item,
            "detail": self.detail,
            "checked_flags": list(self.checked_flags),
            "checked_agents": list(self.checked_agents),
            "checked_repos": list(self.checked_repos),
            "registered_repo_ids": list(self.registered_repo_ids),
        }


def _default_probe_runner(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> Tuple[int, str, str]:
    proc = subprocess.run(
        list(argv),
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
    )


def _run_probe_cmd(
    runner: Callable[..., Any],
    argv: Sequence[str],
    timeout_s: float,
) -> Tuple[Optional[int], str, str, Optional[str]]:
    try:
        raw = runner(list(argv), cwd=None, env=None, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return None, "", "", "command timed out"
    except OSError as exc:
        return None, "", "", f"command failed to execute: {exc}"
    except Exception as exc:
        return None, "", "", f"runner error: {exc}"

    if hasattr(raw, "returncode") and hasattr(raw, "stdout"):
        rc = raw.returncode
        out = raw.stdout
        err = getattr(raw, "stderr", "")
    elif isinstance(raw, tuple) and len(raw) == 2:
        rc, out = raw
        err = ""
    elif isinstance(raw, tuple) and len(raw) == 3:
        rc, out, err = raw
    else:
        return None, "", "", "malformed runner result"

    if not _is_strict_int(rc) or not isinstance(out, str) or not isinstance(err, str):
        return None, "", "", "malformed runner result"
    return rc, out, err, None


def probe_orca_contract(
    *,
    runner: Optional[Callable[..., Any]] = None,
    orca_cmd: str = "orca",
    required_flags: Sequence[str] = REQUIRED_WORKER_START_FLAGS,
    required_agents: Sequence[str] = (),
    required_repo_selectors: Sequence[str] = (),
    timeout_s: float = 15.0,
) -> ProbeResult:
    """Run `worker-start --help` and `repo list` and fail closed on any missing item."""
    eff_runner = runner or _default_probe_runner
    flags_tuple = tuple(required_flags)
    agents_tuple = tuple(required_agents)
    repos_tuple = tuple(required_repo_selectors)

    help_argv = build_worker_start_help_argv(orca_cmd)
    rc, help_out, help_err, exec_err = _run_probe_cmd(eff_runner, help_argv, timeout_s)
    if exec_err is not None or rc != 0 or not help_out.strip():
        detail = exec_err or (help_err.strip() or f"exit={rc}")
        return ProbeResult(
            ok=False,
            missing_item="command:worker-start --help",
            detail=f"orca worker-start --help failed: {detail}",
            checked_flags=flags_tuple,
            checked_agents=agents_tuple,
            checked_repos=repos_tuple,
        )

    for flag in flags_tuple:
        if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])", help_out):
            return ProbeResult(
                ok=False,
                missing_item=f"flag:{flag}",
                detail=f"required flag {flag} missing from worker-start --help",
                checked_flags=flags_tuple,
                checked_agents=agents_tuple,
                checked_repos=repos_tuple,
            )

    for agent in agents_tuple:
        if not is_valid_orca_agent(agent) or not re.search(
            rf"\b{re.escape(agent)}\b", help_out, re.IGNORECASE
        ):
            return ProbeResult(
                ok=False,
                missing_item=f"agent:{agent}",
                detail=f"required agent {agent} missing from worker-start --help",
                checked_flags=flags_tuple,
                checked_agents=agents_tuple,
                checked_repos=repos_tuple,
            )

    repo_argv = build_repo_list_argv(orca_cmd)
    rc2, repo_out, repo_err, exec_err2 = _run_probe_cmd(eff_runner, repo_argv, timeout_s)
    if exec_err2 is not None or rc2 != 0:
        detail = exec_err2 or (repo_err.strip() or f"exit={rc2}")
        return ProbeResult(
            ok=False,
            missing_item="command:repo list",
            detail=f"orca repo list failed: {detail}",
            checked_flags=flags_tuple,
            checked_agents=agents_tuple,
            checked_repos=repos_tuple,
        )

    try:
        doc = json.loads(repo_out)
    except Exception:
        doc = None
    if (
        not isinstance(doc, Mapping)
        or doc.get("ok") is not True
        or not isinstance(doc.get("result"), Mapping)
        or not isinstance(doc["result"].get("repos"), list)
    ):
        return ProbeResult(
            ok=False,
            missing_item="command:repo list",
            detail="orca repo list returned invalid JSON payload",
            checked_flags=flags_tuple,
            checked_agents=agents_tuple,
            checked_repos=repos_tuple,
        )

    registered_ids: List[str] = []
    for entry in doc["result"]["repos"]:
        if isinstance(entry, Mapping):
            rid = entry.get("id")
            if _is_canonical_str(rid) and rid not in registered_ids:
                registered_ids.append(rid)
    registered_set = set(registered_ids)

    for selector in repos_tuple:
        pid = extract_repo_project_id(selector)
        if pid is None or pid not in registered_set:
            return ProbeResult(
                ok=False,
                missing_item=f"repo:{selector}",
                detail=f"configured project selector {selector} not found in orca repo list",
                checked_flags=flags_tuple,
                checked_agents=agents_tuple,
                checked_repos=repos_tuple,
                registered_repo_ids=tuple(registered_ids),
            )

    return ProbeResult(
        ok=True,
        missing_item=None,
        detail="ok",
        checked_flags=flags_tuple,
        checked_agents=agents_tuple,
        checked_repos=repos_tuple,
        registered_repo_ids=tuple(registered_ids),
    )
