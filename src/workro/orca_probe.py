"""Shared Orca local dispatch contract definition and fail-closed runtime probe.

Single source of truth for Orca's local worker-start / worker-release CLI
contract, valid Orca agent names, pre-submit refusal error codes, and the
stdout ``key=value`` acceptance receipt format. Imported by both
``workro.exec_local`` and fake Orca entries in tests so adapter and test
fixtures cannot silently drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import subprocess
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

WORKER_START_SUBCOMMAND: Tuple[str, str] = ("orchestration", "worker-start")
WORKER_RELEASE_SUBCOMMAND: Tuple[str, str] = ("orchestration", "worker-release")
WORKER_SHOW_SUBCOMMAND: Tuple[str, str] = ("orchestration", "worker-show")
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
})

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
_BASE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_KV_START_RE = re.compile(r"(?:^|\s)([A-Za-z][A-Za-z0-9_]*)=")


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


def build_worker_start_argv(
    orca_cmd: str,
    *,
    repo_selector: str,
    agent: str,
    model: str,
    spec_file: str,
    base_sha: str,
    worktree_mode: str = DEFAULT_WORKTREE_MODE,
    item: Optional[int] = None,
    effort: Optional[str] = None,
) -> List[str]:
    """Build exact contract argv for `orca orchestration worker-start`."""
    if not _is_canonical_str(orca_cmd):
        raise ValueError("orca_cmd must be a canonical non-empty string")
    if worktree_mode not in VALID_WORKTREE_MODES:
        raise ValueError(f"invalid worktree mode: {worktree_mode!r}")
    if not is_valid_base_sha(base_sha):
        raise ValueError(f"base_sha must be a lowercase 40-hex commit SHA: {base_sha!r}")
    if not is_valid_repo_selector(repo_selector):
        raise ValueError(f"repo_selector must use id:<project_id> format: {repo_selector!r}")
    if not is_valid_orca_agent(agent):
        raise ValueError(f"invalid Orca agent: {agent!r}")
    if not _is_canonical_str(model) or any(ch.isspace() for ch in model):
        raise ValueError(f"invalid model: {model!r}")
    effort_args = worker_start_effort_args(model, effort)
    if not _is_canonical_str(spec_file) or not os.path.isabs(spec_file):
        raise ValueError(f"spec_file must be an absolute path: {spec_file!r}")
    argv = [
        orca_cmd,
        *WORKER_START_SUBCOMMAND,
        "--environment",
        LOCAL_ENVIRONMENT,
        "--worktree",
        worktree_mode,
        "--base-branch",
        base_sha,
        "--repo",
        repo_selector,
        "--agent",
        agent,
        "--model",
        model,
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
    for req in REQUIRED_WORKER_START_FLAGS:
        if req not in parsed:
            return None, "missing_required_arg"
    if parsed["--environment"] != LOCAL_ENVIRONMENT:
        return None, "invalid_arguments"
    if parsed["--worktree"] not in VALID_WORKTREE_MODES:
        return None, "invalid_worktree"
    if not is_valid_base_sha(parsed["--base-branch"]):
        return None, "invalid_arguments"
    if not is_valid_repo_selector(parsed["--repo"]):
        return None, "invalid_selector"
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
