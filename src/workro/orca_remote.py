"""Orca supervised-worker adapter helpers for remote-a Codex, Grok, and OpenCode execution."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from . import exec_local, exec_local_support, orca_probe, policy, remote_adapter
from .accept_core import diff_digest_args

PLACEMENT = "remote-a"
SUPPORTED_AGENTS: FrozenSet[str] = frozenset({"codex", "grok", "opencode"})
SUBMIT_POINT = "orca_remote_worker_start_invoked"
REVIEW_VERDICT_FILE = ".workro-review-verdict.json"
ENV_RECORD_PREFIX = "orca_env:"

DEFAULT_POLL_INTERVAL_S = 15.0
DEFAULT_SUBMIT_TIMEOUT_S = 120.0
DEFAULT_POLL_TIMEOUT_S = 30.0
DEFAULT_COLLECT_TIMEOUT_S = 5400.0
DEFAULT_RELEASE_TIMEOUT_S = 30.0
DEFAULT_REVIEW_GIT_TIMEOUT_S = 120.0
MAX_OUTPUT_BYTES = remote_adapter.DEFAULT_MAX_OUTPUT_BYTES

DISPATCH_ID_RE = re.compile(r"^ctx_[a-z0-9]{1,64}$")
_CMD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_OAUTH_ACCOUNT_HANDLE_RE = re.compile(r"^acct-[0-9a-f]{6}$")
_REMOTE_OAUTH_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPO_NAME_SELECTOR_RE = re.compile(r"^name:[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_BLOCKED_CMDS = frozenset({
    "", "env", "sh", "bash", "zsh", "dash", "ash", "ksh", "csh", "tcsh", "fish", "python", "python3",
})
PRE_SUBMIT_ERROR_CODES: FrozenSet[str] = orca_probe.PRE_SUBMIT_ERROR_CODES | frozenset({
    "invalid_repo", "environment_not_found", "invalid_environment", "unknown_environment",
    "invalid_task_title", "spec_file_not_found",
})
_ALLOWED_ORCA_KEYS = frozenset({
    "enabled", "command", "environment", "repo_selector", "repo_selectors", "agents",
    "worker_identity", "poll_interval_s", "timeouts", "base",
    "oauth_remote_accounts", "oauth_select_ssh_host",
})
_ALLOWED_TIMEOUT_KEYS = frozenset({"submit_s", "poll_s", "collect_s", "release_s"})
_ALLOWED_IDENTITY_KEYS = frozenset({"name", "email"})
_TIMEOUT_CAPS = {"submit_s": 3600.0, "poll_s": 3600.0, "collect_s": 86400.0, "release_s": 3600.0}
_SUBMISSION_ID_EVIDENCE_RE = re.compile(
    r'(?i)(?:["\']|\b)(?:dispatch[_-]?id|terminal(?:[_-]?id)?|run[_-]?id|session[_-]?id)["\']?\s*[:=]\s*'
    r'(?!(?:null|none)\b|""(?![^"])|\'\'(?![^\'])|[,}\]]|$)\S'
)
_FAILED_STATES = frozenset({"failed", "cancelled", "canceled", "abandoned"})
NON_TERMINAL_UNKNOWN_REASONS: FrozenSet[str] = frozenset({
    "server_record", "waiting_on_human_unknown", "invalid_waiting_on_human", "succeeded_waiting_on_human",
})
# worker-show names an open question as "<reason> (via <source>)", e.g. "interactive prompt (via hook)".
_WAITING_REASON_RE = re.compile(r"\S.* \(via [^()\s][^()]*\)", re.DOTALL)
_SAFE_ERR_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SEEN_DISPATCH_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(ctx_[a-z0-9]+)(?![A-Za-z0-9_])")
_IDENTITY_NAME_BANNED = ("<", ">", "\n", "\r", "\x00")


@dataclass(frozen=True)
class WorkerIdentity:
    name: str
    email: str


@dataclass(frozen=True)
class OrcaTimeouts:
    submit_s: float = DEFAULT_SUBMIT_TIMEOUT_S
    poll_s: float = DEFAULT_POLL_TIMEOUT_S
    collect_s: float = DEFAULT_COLLECT_TIMEOUT_S
    release_s: float = DEFAULT_RELEASE_TIMEOUT_S


@dataclass(frozen=True)
class OrcaRemoteConfig:
    command: str
    environment: str
    repo_selector: Optional[str]
    repo_selectors: Mapping[str, str]
    agents: FrozenSet[str]
    worker_identity: WorkerIdentity
    enabled: bool = False
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    timeouts: OrcaTimeouts = OrcaTimeouts()
    base: Optional[str] = None
    oauth_remote_accounts: Mapping[str, str] = field(default_factory=dict)
    oauth_select_ssh_host: Optional[str] = None

    def resolve_repo_selector(self, repo_key: Optional[str]) -> Optional[str]:
        if isinstance(repo_key, str) and repo_key in self.repo_selectors:
            return self.repo_selectors[repo_key]
        return self.repo_selector


@dataclass(frozen=True)
class WorkerPollResult:
    status: str  # "done" | "failed" | "running" | "needs_human" | "unknown"
    raw_state: Optional[str] = None
    waiting_on_human: bool = False
    dispatch_id: Optional[str] = None
    task_title: Optional[str] = None
    reason: Optional[str] = None
    liveness_allows_death: bool = False


@dataclass(frozen=True)
class SubmitClassification:
    outcome: str  # "submitted" | "rejected" | "unknown_submitted"
    dispatch_id: Optional[str] = None
    reason: Optional[str] = None


def _is_valid_token(val: Any) -> bool:
    return (
        exec_local._is_canonical_str(val) and ".." not in val and not val.startswith("-")
        and not any(ch.isspace() for ch in val) and not exec_local._contains_secret_shape(val)
    )


def _is_positive_finite(val: Any, *, max_val: float) -> bool:
    if type(val) is int:
        return 0 < val <= max_val
    return type(val) is float and math.isfinite(val) and 0 < val <= max_val


def _is_blocked_launcher_name(name: str) -> bool:
    low = name.lower()
    return low in _BLOCKED_CMDS or bool(re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", low))


def _require_positive_attempt(attempt_id: Any) -> None:
    if type(attempt_id) is not int or attempt_id < 1:
        raise ValueError("attempt_id must be a positive integer")


def _nested_field(primary: Any, container: Any, key: str) -> Any:
    if primary is None and isinstance(container, Mapping):
        return container.get(key)
    return primary


_TERMINAL_STATES = _FAILED_STATES | {"succeeded"}
_SETTLED_TERMINAL_STATES = frozenset({"released", "closed"})


def _settled_marker(result: Mapping[str, Any], key: str) -> Optional[str]:
    raw = _nested_field(result.get(key), result.get("worker"), key)
    return raw.strip().lower() if isinstance(raw, str) else None


def _has_settled_terminal_state(result: Mapping[str, Any]) -> bool:
    """True when at least one terminalState is present and every present value is in _SETTLED_TERMINAL_STATES."""
    values: List[Any] = []
    for block in (result, result.get("worker")):
        if isinstance(block, Mapping) and block.get("terminalState") is not None:
            values.append(block.get("terminalState"))
    projection = result.get("projection")
    resource = projection.get("resource") if isinstance(projection, Mapping) else None
    if isinstance(resource, Mapping) and resource.get("terminalState") is not None:
        values.append(resource.get("terminalState"))
    return bool(values) and all(
        exec_local._is_canonical_str(v) and v.lower() in _SETTLED_TERMINAL_STATES for v in values
    )


def _worker_is_settled(result: Mapping[str, Any]) -> bool:
    """True when the worker reports it has settled: stage settled, liveness exited, or terminal released/closed."""
    return (
        _settled_marker(result, "stage") == "settled"
        or _settled_marker(result, "liveness") == "exited"
        or _settled_marker(result, "terminalState") in _SETTLED_TERMINAL_STATES
        or _has_settled_terminal_state(result)
    )


def _liveness_allows_death(result: Mapping[str, Any]) -> bool:
    """Require every reported liveness value to be canonical, dead (or unverifiable when terminalState is released/closed) and consistent."""
    allow_unverifiable = _has_settled_terminal_state(result)
    seen = None
    for record in (result, result.get("worker")):
        if not isinstance(record, Mapping) or record.get("liveness") is None:
            continue
        raw = record["liveness"]
        if not exec_local._is_canonical_str(raw):
            return False
        value = raw.lower()
        allowed = value in exec_local_support._DEAD_WORKER_LIVENESS or (allow_unverifiable and value == "unverifiable")
        if not allowed or (seen is not None and value != seen):
            return False
        seen = value
    return True


def _poll_row(status: str, *, raw_state: Optional[str] = None, waiting: bool = False,
              dispatch_id: Optional[str] = None, task_title: Optional[str] = None,
              reason: Optional[str] = None, liveness_allows_death: bool = False) -> WorkerPollResult:
    return WorkerPollResult(status=status, raw_state=raw_state, waiting_on_human=waiting,
                            dispatch_id=dispatch_id, task_title=task_title, reason=reason,
                            liveness_allows_death=liveness_allows_death)


def is_valid_dispatch_id(raw: Any) -> bool:
    """Validate Orca dispatchId strictly against ``ctx_[a-z0-9]+``."""
    return isinstance(raw, str) and bool(DISPATCH_ID_RE.fullmatch(raw))


def validate_command(raw: Any, *, check_exec: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """Validate Orca CLI command name or absolute executable path from config."""
    if raw is None or raw == "":
        return None, "missing_orca_command"
    if (not exec_local._is_canonical_str(raw) or any(ch.isspace() for ch in raw) or raw.startswith("-")
            or ".." in raw or "\\" in raw or exec_local._contains_secret_shape(raw)):
        return None, "invalid_orca_command"
    if "/" in raw:
        try:
            cmd = remote_adapter.validate_entry_path(raw)
        except ValueError:
            return None, "invalid_orca_command"
        if check_exec and (not os.path.isfile(cmd) or not os.access(cmd, os.X_OK)):
            return None, "orca_command_not_executable"
        return cmd, None
    if not _CMD_NAME_RE.fullmatch(raw) or _is_blocked_launcher_name(raw):
        return None, "invalid_orca_command"
    if check_exec:
        resolved = shutil.which(raw)
        if not resolved or _is_blocked_launcher_name(Path(resolved).name):
            return None, "orca_command_not_executable"
    return raw, None


def validate_environment(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    if raw is None or raw == "":
        return None, "missing_orca_environment"
    if (not _is_valid_token(raw) or not _ENV_NAME_RE.fullmatch(raw) or raw.lower() == "local"
            or exec_local._contains_sensitive_ledger_value(raw)):
        return None, "invalid_orca_environment"
    return raw, None


def is_valid_repo_selector(raw: Any) -> bool:
    if not _is_valid_token(raw):
        return False
    if orca_probe.is_valid_repo_selector(raw):
        return True
    return bool(_REPO_NAME_SELECTOR_RE.fullmatch(raw)) and "//" not in raw


def validate_worker_identity(raw: Any) -> Tuple[Optional[WorkerIdentity], Optional[str]]:
    if raw is None:
        return None, "missing_orca_worker_identity"
    if type(raw) is not dict or set(raw) != _ALLOWED_IDENTITY_KEYS:
        return None, "invalid_orca_worker_identity"
    name, email = raw.get("name"), raw.get("email")
    if (not exec_local._is_canonical_str(name) or len(name) > 120
            or any(ch in name for ch in _IDENTITY_NAME_BANNED) or exec_local._contains_secret_shape(name)):
        return None, "invalid_orca_worker_identity"
    if (not exec_local._is_canonical_str(email) or any(ch.isspace() for ch in email)
            or not _EMAIL_RE.fullmatch(email) or exec_local._contains_secret_shape(email)):
        return None, "invalid_orca_worker_identity"
    return WorkerIdentity(name=name, email=email), None


def validate_timeouts(raw: Any) -> Tuple[Optional[OrcaTimeouts], Optional[str]]:
    if raw is None:
        return OrcaTimeouts(), None
    if type(raw) is not dict or not set(raw).issubset(_ALLOWED_TIMEOUT_KEYS):
        return None, "invalid_orca_timeouts"
    vals = {key: getattr(OrcaTimeouts(), key) for key in _TIMEOUT_CAPS}
    for key, val in raw.items():
        if not _is_positive_finite(val, max_val=_TIMEOUT_CAPS[key]):
            return None, "invalid_orca_timeouts"
        vals[key] = float(val)
    return OrcaTimeouts(**vals), None


def _take(pair: Tuple[Any, Optional[str]]) -> Any:
    val, err = pair
    if err or val is None:
        raise _ConfigRejected(err)
    return val


class _ConfigRejected(Exception):
    def __init__(self, code: Optional[str]) -> None:
        self.code = code


def _repo_selectors(raw_single: Any, raw_map: Any) -> Tuple[Optional[str], Dict[str, str]]:
    single: Optional[str] = None
    if raw_single is not None:
        if not is_valid_repo_selector(raw_single):
            raise _ConfigRejected("invalid_orca_repo_selector")
        single = raw_single
    sel_map: Dict[str, str] = {}
    if raw_map is not None:
        if type(raw_map) is not dict:
            raise _ConfigRejected("invalid_orca_repo_selector")
        for repo_key, sel_val in raw_map.items():
            if (not exec_local._is_canonical_str(repo_key) or ".." in repo_key
                    or not exec_local._REPO_KEY_RE.match(repo_key) or not is_valid_repo_selector(sel_val)):
                raise _ConfigRejected("invalid_orca_repo_selector")
            sel_map[repo_key] = sel_val
    if single is None and not sel_map:
        raise _ConfigRejected("missing_orca_repo_selector")
    return single, sel_map


def _agent_set(raw_agents: Any) -> FrozenSet[str]:
    if raw_agents is None:
        raise _ConfigRejected("missing_orca_agents")
    if type(raw_agents) is not list or not raw_agents:
        raise _ConfigRejected("invalid_orca_agents")
    seen: set = set()
    for item in raw_agents:
        if not isinstance(item, str) or item not in SUPPORTED_AGENTS or item in seen:
            raise _ConfigRejected("invalid_orca_agents")
        seen.add(item)
    return frozenset(seen)


def _poll_interval(raw_poll: Any) -> float:
    if raw_poll is None:
        return DEFAULT_POLL_INTERVAL_S
    if not _is_positive_finite(raw_poll, max_val=3600.0):
        raise _ConfigRejected("invalid_orca_poll_interval")
    return float(raw_poll)


def is_valid_oauth_account_handle(raw: Any) -> bool:
    """Validate local OAuth account handle strictly against ``acct-[0-9a-f]{6}``."""
    return exec_local._is_valid_orca_oauth_account_handle(raw) and bool(_OAUTH_ACCOUNT_HANDLE_RE.fullmatch(raw))


def is_valid_remote_oauth_account_id(raw: Any) -> bool:
    """Validate remote Orca account ID as a strict safe token (no whitespace, /, .., or secret shape)."""
    return _is_valid_token(raw) and "/" not in raw and bool(_REMOTE_OAUTH_TOKEN_RE.fullmatch(raw))


def is_valid_ssh_host(raw: Any) -> bool:
    """Validate SSH host alias/hostname as a safe non-flag token (no whitespace, shell chars, .., or secret shape)."""
    return _is_valid_token(raw) and "/" not in raw and bool(_REMOTE_OAUTH_TOKEN_RE.fullmatch(raw))


def _oauth_remote_accounts(raw_map: Any) -> Dict[str, str]:
    if raw_map is None:
        return {}
    if type(raw_map) is not dict:
        raise _ConfigRejected("invalid_orca_config")
    out: Dict[str, str] = {}
    for local_handle, remote_id in raw_map.items():
        if not is_valid_oauth_account_handle(local_handle) or not is_valid_remote_oauth_account_id(remote_id):
            raise _ConfigRejected("invalid_orca_config")
        out[local_handle] = remote_id
    return dict(out)


def _oauth_select_ssh_host(raw_host: Any) -> Optional[str]:
    if raw_host is None:
        return None
    if not is_valid_ssh_host(raw_host):
        raise _ConfigRejected("invalid_orca_config")
    return raw_host


def parse_orca_remote_config(
    raw: Any,
    *,
    check_exec: bool = False,
) -> Tuple[Optional[OrcaRemoteConfig], Optional[str]]:
    """Strictly validate an ``orca`` config block from ``local-exec.json``."""
    try:
        if raw is None:
            raise _ConfigRejected("missing_orca_config")
        if type(raw) is not dict or not set(raw).issubset(_ALLOWED_ORCA_KEYS):
            raise _ConfigRejected("invalid_orca_config")
        enabled = raw.get("enabled", False)
        if type(enabled) is not bool:
            raise _ConfigRejected("invalid_orca_enabled")
        command = _take(validate_command(raw.get("command"), check_exec=check_exec))
        environment = _take(validate_environment(raw.get("environment")))
        single_sel, sel_map = _repo_selectors(raw.get("repo_selector"), raw.get("repo_selectors"))
        agents = _agent_set(raw.get("agents"))
        identity = _take(validate_worker_identity(raw.get("worker_identity")))
        poll_interval_s = _poll_interval(raw.get("poll_interval_s"))
        timeouts = _take(validate_timeouts(raw.get("timeouts")))
        base = raw.get("base")
        if base is not None and not _is_valid_token(base):
            raise _ConfigRejected("invalid_orca_base")
        oauth_remote_accounts = _oauth_remote_accounts(raw.get("oauth_remote_accounts"))
        oauth_select_ssh_host = _oauth_select_ssh_host(raw.get("oauth_select_ssh_host"))
        return OrcaRemoteConfig(
            command=command, environment=environment, repo_selector=single_sel, repo_selectors=sel_map,
            agents=agents, worker_identity=identity, enabled=enabled,
            poll_interval_s=poll_interval_s, timeouts=timeouts, base=base,
            oauth_remote_accounts=oauth_remote_accounts, oauth_select_ssh_host=oauth_select_ssh_host,
        ), None
    except _ConfigRejected as exc:
        return None, exc.code


def coerce_valid_config(raw: Any) -> Optional[OrcaRemoteConfig]:
    """Return a validated, enabled ``OrcaRemoteConfig`` or ``None`` (fail-closed)."""
    if isinstance(raw, OrcaRemoteConfig):
        return raw if raw.enabled else None
    if type(raw) is not dict:
        return None
    cfg, err = parse_orca_remote_config(raw, check_exec=False)
    return cfg if err is None and cfg is not None and cfg.enabled else None


def load_orca_remote_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    check_exec: bool = False,
) -> Tuple[Optional[OrcaRemoteConfig], Optional[str]]:
    """Load the ``orca`` block from WORKRO_CONFIG_DIR/local-exec.json.

    Requires ``enabled: true`` (default false); otherwise ``remote_a_orca_unconfigured``.
    """
    try:
        doc = exec_local._read_regular_json(
            policy.resolve_config_dir(config_dir) / "local-exec.json",
            missing_code="missing_exec_config",
            invalid_code="invalid_exec_config",
        )
    except exec_local.ExecLocalError as exc:
        return None, exc.code
    raw_orca = doc.get("orca")
    eff_check_exec = bool(check_exec and type(raw_orca) is dict and raw_orca.get("enabled") is True)
    cfg, err = parse_orca_remote_config(raw_orca, check_exec=eff_check_exec)
    if err or cfg is None:
        return None, err
    if not cfg.enabled:
        return None, "remote_a_orca_unconfigured"
    return cfg, None


def format_environment_binding(environment: str, *, attempt_id: int = 1) -> str:
    """Persist environment and attempt flag with ``;``/``=``, which ``_ENV_NAME_RE`` forbids.

    A name ending in ``:attempt_task`` therefore cannot collide with the flag.
    """
    env_val, err = validate_environment(environment)
    if err or env_val is None:
        raise ValueError(f"invalid Orca environment: {environment!r}")
    _require_positive_attempt(attempt_id)
    return f"{ENV_RECORD_PREFIX}{env_val};attempt_task={'1' if attempt_id > 1 else '0'}"


def parse_environment_binding(
    raw: Any,
    *,
    expected_env: Optional[str] = None,
) -> Tuple[Optional[str], bool]:
    """Parse ``orca_env:<environment>;attempt_task=<0|1>``.

    An unflagged body is the full environment name with the attempt flag false.
    ``expected_env`` is accepted for existing callers and is not used to strip a
    trailing ``:attempt_task`` suffix: that alias read ``prod:attempt_task`` as ``prod``.
    """
    del expected_env
    if not isinstance(raw, str) or not raw.startswith(ENV_RECORD_PREFIX):
        return None, False
    body = raw[len(ENV_RECORD_PREFIX):]
    attempt = False
    if ";" in body:
        env_raw, flag = body.split(";", 1)
        if flag == "attempt_task=1":
            attempt = True
        elif flag != "attempt_task=0":
            return None, False
    else:
        env_raw = body
    env_val, err = validate_environment(env_raw)
    if err or env_val is None:
        return None, False
    return env_val, attempt


def is_orca_submit_event(ev: Optional[Mapping[str, Any]]) -> bool:
    """Return True if a ledger submit event belongs to the remote-a Orca path."""
    if not isinstance(ev, Mapping):
        return False
    if ev.get("placement") == PLACEMENT and ev.get("agent") in SUPPORTED_AGENTS:
        return True
    reason = ev.get("reason")
    return isinstance(reason, str) and reason.startswith(ENV_RECORD_PREFIX)


def build_task_title(task_id: str, node_id: str, attempt_id: int) -> str:
    """Build a deterministic, secret-free Orca task title for submit."""
    if not _is_valid_token(task_id):
        raise ValueError("invalid task_id for Orca task title")
    if not _is_valid_token(node_id):
        raise ValueError("invalid node_id for Orca task title")
    _require_positive_attempt(attempt_id)
    title = f"workro:{task_id}:{node_id}:a{attempt_id}"
    if exec_local._contains_secret_shape(title):
        raise ValueError("secret shape in task title")
    return title


def build_review_verdict_payload(
    repo: str,
    base_ref: str,
    tip: str,
    diff_sha256: str,
    verdict: Union[str, Mapping[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """Serialize and locally validate the strict 5-key review verdict JSON."""
    from . import accept

    norm_base = accept._normalize_git_sha(base_ref)
    norm_tip = accept._normalize_git_sha(tip)
    norm_diff = accept._normalize_sha256(diff_sha256)
    if not accept._is_valid_repo_name(repo):
        return None, "invalid_verdict_repo"
    if norm_base is None or norm_tip is None:
        return None, "invalid_verdict_sha"
    if norm_diff is None:
        return None, "invalid_verdict_diff_sha256"
    if isinstance(verdict, Mapping):
        try:
            verdict_str = json.dumps(dict(verdict), ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return None, "invalid_verdict_decision"
    elif isinstance(verdict, str):
        verdict_str = verdict
    else:
        return None, "invalid_verdict_decision"
    doc = {
        "repo": repo,
        "base": norm_base,
        "tip": norm_tip,
        "diff_sha256": norm_diff,
        "verdict": verdict_str,
    }
    clean, err, _ = accept._validate_strict_verdict(doc, expected_binding=(repo, norm_base, norm_tip))
    if err or clean is None or clean["repo"] != repo or clean["diff_sha256"] != norm_diff:
        return None, err or "invalid_verdict_schema"
    return json.dumps(doc, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n", None


def write_and_push_review_verdict(
    cwd: Union[str, Path],
    *,
    repo: str,
    base_ref: str,
    tip: str,
    diff_sha256: str,
    verdict_branch: str,
    verdict: Union[str, Mapping[str, Any]],
    expected_repo: Optional[str] = None,
    git_cmd: str = "git",
    runner: Any = None,
    git_timeout_s: float = DEFAULT_REVIEW_GIT_TIMEOUT_S,
) -> Tuple[Optional[str], Optional[str]]:
    """Trusted verdict wrapper: validate locally, commit verdict-only child of tip, and push."""
    from . import accept

    if expected_repo is not None and repo != expected_repo:
        return None, "invalid_binding"
    if type(git_timeout_s) not in (int, float) or not math.isfinite(git_timeout_s) or git_timeout_s <= 0:
        return None, "invalid_timeout"
    eff_git_timeout = float(git_timeout_s)
    payload, err = build_review_verdict_payload(repo, base_ref, tip, diff_sha256, verdict)
    if err or payload is None:
        return None, err or "invalid_verdict_schema"
    if not accept._is_valid_branch_name(verdict_branch) or exec_local._contains_sensitive_ledger_value(verdict_branch):
        return None, "invalid_remote_branch"
    norm_base = accept._normalize_git_sha(base_ref)
    norm_tip = accept._normalize_git_sha(tip)
    norm_diff = accept._normalize_sha256(diff_sha256)
    assert norm_base and norm_tip and norm_diff
    run_fn = runner or exec_local.default_runner
    wd = os.fspath(cwd)

    def _diff_runner(argv: Sequence[str], **kw: Any) -> Any:
        eff_argv = [git_cmd, *argv[1:]] if (argv and argv[0] == "git" and git_cmd != "git") else list(argv)
        raw_timeout = kw.get("timeout")
        eff_timeout = eff_git_timeout if (raw_timeout is None or type(raw_timeout) not in (int, float) or not math.isfinite(raw_timeout) or raw_timeout <= 0) else float(raw_timeout)
        res = exec_local._invoke_runner(run_fn, eff_argv, cwd=kw.get("cwd"), env=kw.get("env"), timeout=eff_timeout)
        return accept.CommandResult(res.returncode, res.stdout, res.stderr)

    actual_diff, _, diff_err = accept.compute_diff_sha256(wd, norm_base, norm_tip, runner=_diff_runner)
    if diff_err or actual_diff != norm_diff:
        return None, "review_diff_hash_mismatch"

    def _git(*args: str) -> Tuple[bool, str]:
        try:
            res = exec_local._invoke_runner(run_fn, [git_cmd, "-C", wd, *args], timeout=eff_git_timeout)
        except (subprocess.TimeoutExpired, OSError, exec_local.ExecLocalError):
            return False, ""
        return res.returncode == 0, res.stdout

    if not _git("checkout", "--detach", norm_tip)[0]:
        return None, "verdict_checkout_failed"
    verdict_path = Path(wd) / REVIEW_VERDICT_FILE
    verdict_path.write_text(payload, encoding="utf-8")
    if not _git("add", "--", REVIEW_VERDICT_FILE)[0]:
        return None, "verdict_stage_failed"
    if not _git("commit", "-m", "Review verdict")[0]:
        return None, "verdict_commit_failed"
    ok_sha, sha_out = _git("rev-parse", "--verify", "HEAD")
    child_sha = accept._normalize_git_sha(sha_out.strip()) if ok_sha else None
    ok_par, par_out = _git("rev-list", "--parents", "-n", "1", "HEAD")
    if not child_sha or not ok_par or par_out.strip().split() != [child_sha, norm_tip]:
        return None, "review_verdict_wrong_parent"
    ok_dt, dt_out = _git("diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-commit-id", norm_tip, child_sha)
    rows, dt_err = accept._parse_git_diff_raw_z(dt_out) if ok_dt else ([], "diff_tree_failed")
    if dt_err or rows != [("000000", "100644", "A", REVIEW_VERDICT_FILE)]:
        return None, "review_verdict_wrong_files"
    if not _git("push", "origin", f"HEAD:refs/heads/{verdict_branch}")[0]:
        return None, "verdict_push_failed"
    return child_sha, None


def review_verdict_instructions(
    repo: str,
    writer_branch: str,
    tip: str,
    base_ref: str,
    diff_sha256: Optional[str] = None,
    *,
    verdict_branch: Optional[str] = None,
) -> str:
    """#70 review delivery: strict 5-key verdict committed on the writer tip."""
    pinned_diff = diff_sha256 if isinstance(diff_sha256, str) and diff_sha256 else "<computed SHA-256>"
    digest_command = ["git", *diff_digest_args(base_ref, tip)]
    target_ref = f"refs/heads/{verdict_branch}" if isinstance(verdict_branch, str) and verdict_branch else "<verdict-branch>"
    lines = [
        "For this review, the delivery instructions here override any verdict path in the task spec.",
        f"- Fetch the writer branch `refs/heads/{writer_branch}` from origin and review immutable tip `{tip}` against `{base_ref}`.",
        f"- Exact pinned binding: `repo`={json.dumps(repo)}, `base`={json.dumps(base_ref)}, `tip`={json.dumps(tip)}, `diff_sha256`={json.dumps(pinned_diff)}.",
        f"- Write `{REVIEW_VERDICT_FILE}` with exactly five JSON keys: `repo` ({repo}), `base` ({base_ref}), `tip` ({tip}), `diff_sha256` ({pinned_diff}), and `verdict`.",
        f"- Hash the output of `{shlex.join(digest_command)}` with SHA-256 and confirm it equals `{pinned_diff}`.",
        "- Use `approve` for a passing verdict or serialize the rejection findings inside the `verdict` string.",
        f"- Validate `{REVIEW_VERDICT_FILE}` locally (exact 5 keys, exact `repo`/`base`/`tip`/`diff_sha256`, non-empty `verdict`), make a single commit directly on `{tip}` adding only `{REVIEW_VERDICT_FILE}`, then push it to the verdict branch above (`git push origin HEAD:{target_ref}`).",
    ]
    if (isinstance(diff_sha256, str) and diff_sha256
            and isinstance(verdict_branch, str) and verdict_branch
            and all("'" not in tok for tok in (repo, base_ref, tip, diff_sha256, verdict_branch))):
        wrapper = (
            "python3 -c 'import hashlib,json,os,subprocess; "
            f"repo,base,tip,want,br={json.dumps(repo)},{json.dumps(base_ref)},{json.dumps(tip)},{json.dumps(diff_sha256)},{json.dumps(verdict_branch)}; "
            "v=os.environ.get(\"WORKRO_VERDICT\",\"\").strip(); assert v; "
            f"d=subprocess.check_output({json.dumps(digest_command)}); "
            "assert hashlib.sha256(d).hexdigest()==want; "
            "doc={\"repo\":repo,\"base\":base,\"tip\":tip,\"diff_sha256\":want,\"verdict\":v}; "
            "assert list(doc)==[\"repo\",\"base\",\"tip\",\"diff_sha256\",\"verdict\"] and doc[\"repo\"]==repo; "
            "subprocess.run([\"git\",\"checkout\",\"--detach\",tip],check=True); "
            f"open({json.dumps(REVIEW_VERDICT_FILE)},\"w\",encoding=\"utf-8\").write(json.dumps(doc,ensure_ascii=True,separators=(\",\",\":\"))+\"\\n\"); "
            f"subprocess.run([\"git\",\"add\",\"--\",{json.dumps(REVIEW_VERDICT_FILE)}],check=True); "
            "subprocess.run([\"git\",\"commit\",\"-m\",\"Review verdict\"],check=True); "
            "subprocess.run([\"git\",\"push\",\"origin\",f\"HEAD:refs/heads/{br}\"],check=True)'"
        )
        lines.append(f"- Trusted verdict wrapper (set `WORKRO_VERDICT` to `approve` or serialized rejection findings): `{wrapper}`")
    return "\n".join(lines)


def compose_worker_spec(
    base_prompt: str,
    *,
    branch: str,
    base_ref: str,
    identity: WorkerIdentity,
    review: Optional[Union[Tuple[str, str, str], Tuple[str, str, str, Optional[str]]]] = None,
) -> str:
    """Append remote-a Orca git identity, branch push, and final SHA instructions to the spec."""
    if not exec_local._is_canonical_str(branch) or not branch.startswith("workro/") or any(ch.isspace() for ch in branch):
        raise ValueError(f"invalid target branch: {branch!r}")
    if not _is_valid_token(base_ref):
        raise ValueError(f"invalid base_ref: {base_ref!r}")
    footer = "\n".join((
        "---",
        "Remote Orca Worker Git & Delivery Instructions:",
        f"- Base ref/commit: {base_ref}",
        f"- Commit as neutral git identity (author and committer): {identity.name} <{identity.email}>",
        f"  (git config user.name \"{identity.name}\" && git config user.email \"{identity.email}\")",
        f"- Push ONLY branch `{branch}` to `origin` (`git push origin HEAD:refs/heads/{branch}`). Never push any other branch or tag.",
        "- End your final report with the exact pushed commit SHA (`pushed_sha: <40-hex-sha>`).",
    ))
    if review is not None:
        repo, writer_branch, tip = review[:3]
        diff_sha256 = review[3] if len(review) > 3 else None
        footer += "\n" + review_verdict_instructions(
            repo, writer_branch, tip, base_ref, diff_sha256=diff_sha256, verdict_branch=branch,
        )
    return f"{base_prompt.rstrip()}\n\n{footer}\n"


def _assert_safe_argv(argv: Sequence[str]) -> List[str]:
    out = list(argv)
    if any(not isinstance(arg, str) or "\x00" in arg or exec_local._contains_secret_shape(arg) for arg in out):
        raise ValueError("secret_in_argv")
    return out


def resolve_remote_orca_agent(
    lane_id: Optional[str],
    declared_agent: str,
    config_dir: Any,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve remote-a Orca ``--agent`` from ``lanes.json`` ``orca_agent``, else ``declared_agent``."""
    try:
        lanes_map = exec_local.load_lanes_config(config_dir=config_dir)
    except exec_local.ExecLocalError as exc:
        if exc.code != "missing_lanes_config":
            return None, exc.code
        lanes_map = None
    if lanes_map is not None and isinstance(lane_id, str):
        lane_cfg = lanes_map.get(lane_id)
        if lane_cfg is not None and lane_cfg.orca_agent is not None:
            if lane_cfg.orca_agent not in SUPPORTED_AGENTS:
                return None, "remote_a_orca_unconfigured"
            return lane_cfg.orca_agent, None
    return declared_agent, None


def build_worktree_create_argv(
    cfg: OrcaRemoteConfig,
    *,
    repo_key: str,
    name: str,
    base_sha: str,
) -> List[str]:
    """Build exact argv list (no shell) for remote-a ``orca worktree create``."""
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    env_val, env_err = validate_environment(cfg.environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    repo_selector = cfg.resolve_repo_selector(repo_key)
    if not repo_selector or not is_valid_repo_selector(repo_selector):
        raise ValueError("missing_orca_repo_selector")
    return _assert_safe_argv(
        orca_probe.build_worktree_create_argv(
            cfg.command,
            environment=env_val,
            name=name,
            repo_selector=repo_selector,
            base_sha=base_sha,
        )
    )


def build_worktree_rm_argv(cfg: OrcaRemoteConfig, worktree_selector: str) -> List[str]:
    """Build exact argv list (no shell) for remote-a ``orca worktree rm``."""
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    env_val, env_err = validate_environment(cfg.environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    return _assert_safe_argv(
        orca_probe.build_worktree_rm_argv(
            cfg.command,
            environment=env_val,
            worktree_selector=worktree_selector,
        )
    )


def precreate_remote_worktree(
    cfg: OrcaRemoteConfig,
    *,
    repo_key: str,
    task_id: str,
    node_id: str,
    attempt_id: int,
    base_sha: str,
    spawn_fn: Callable[..., Tuple[Optional[int], str, str, Optional[str]]],
    runner: Any,
    timeout_s: float,
    deadline: Optional[float],
    monotonic: Callable[[], float],
    pre_spawn_gate: Optional[Callable[[], Optional[str]]],
) -> Tuple[Optional[str], Optional[str]]:
    """Pre-create a remote worktree pinned to ``base_sha``; returns ``(worktree_id, error_reason)``."""
    try:
        wt_name = orca_probe.build_opencode_worktree_name(task_id, node_id, attempt_id)
        create_argv = build_worktree_create_argv(cfg, repo_key=repo_key, name=wt_name, base_sha=base_sha)
    except ValueError as exc:
        msg = str(exc)
        return None, msg if msg in ("missing_orca_repo_selector", "secret_in_argv") else "orca_worktree_create_failed"
    rc, stdout, _stderr, run_err = spawn_fn(
        create_argv,
        runner=runner,
        timeout_s=float(timeout_s),
        deadline=deadline,
        monotonic=monotonic,
        require_complete_stderr=False,
        pre_spawn_gate=pre_spawn_gate,
    )
    if isinstance(run_err, str) and run_err.startswith("pre_spawn_gate:"):
        return None, run_err.split(":", 1)[1]
    if run_err in ("deadline_exceeded", "timeout"):
        return None, "orca_submit_timeout"
    if run_err is not None or rc != 0:
        leaked_wt_id = orca_probe.extract_worktree_id_best_effort(stdout)
        if leaked_wt_id is not None:
            remove_remote_worktree_best_effort(cfg, leaked_wt_id, spawn_fn=spawn_fn, runner=runner)
        return None, "orca_worktree_create_failed"
    parsed = orca_probe.parse_worktree_create_result(stdout)
    if parsed is None:
        leaked_wt_id = orca_probe.extract_worktree_id_best_effort(stdout)
        if leaked_wt_id is not None:
            remove_remote_worktree_best_effort(cfg, leaked_wt_id, spawn_fn=spawn_fn, runner=runner)
        return None, "worktree_create_invalid_output"
    return parsed["id"], None


def remove_remote_worktree_best_effort(
    cfg: OrcaRemoteConfig,
    worktree_id: Optional[str],
    *,
    spawn_fn: Callable[..., Tuple[Optional[int], str, str, Optional[str]]],
    runner: Any,
    timeout_s: Optional[float] = None,
    deadline: Optional[float] = None,
    monotonic: Optional[Callable[[], float]] = None,
    pre_spawn_gate: Optional[Callable[[], Optional[str]]] = None,
) -> bool:
    """Best-effort remove a pre-created remote worktree (never raises).

    Returns True iff removal succeeded or Orca explicitly reported the worktree is already gone.
    """
    if not isinstance(worktree_id, str) or not orca_probe.is_valid_worktree_id(worktree_id):
        return False
    try:
        rm_argv = build_worktree_rm_argv(cfg, f"id:{worktree_id}")
        eff_t = min(float(cfg.timeouts.release_s), 15.0) if timeout_s is None else float(timeout_s)
        rc, stdout, stderr, run_err = spawn_fn(
            rm_argv,
            runner=runner,
            timeout_s=eff_t,
            deadline=deadline,
            monotonic=monotonic,
            require_complete_stderr=False,
            pre_spawn_gate=pre_spawn_gate,
        )
        return orca_probe.is_worktree_rm_confirmed(rc, stdout, stderr, run_err)
    except Exception:
        return False


def build_worker_start_argv(
    cfg: OrcaRemoteConfig,
    *,
    repo_key: Optional[str] = None,
    agent: str,
    task_title: str,
    spec_file: str,
    model: Optional[str] = None,
    base_sha: Optional[str] = None,
    existing_worktree: Optional[str] = None,
    effort: Optional[str] = None,
) -> List[str]:
    """Build exact argv list (no shell) for remote-a ``orca orchestration worker-start``."""
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    if agent not in SUPPORTED_AGENTS or agent not in cfg.agents:
        raise ValueError(f"unsupported or unconfigured remote-a Orca agent: {agent!r}")
    if (not exec_local._is_canonical_str(task_title) or task_title.startswith("-")
            or any(ch in task_title for ch in ("\n", "\r", "\x00"))):
        raise ValueError("invalid task_title")
    if (not exec_local._is_canonical_str(spec_file) or not os.path.isabs(spec_file)
            or ".." in Path(spec_file).parts):
        raise ValueError("spec_file must be a clean absolute path")
    if model is not None and not _is_valid_token(model):
        raise ValueError(f"invalid model: {model!r}")
    if effort is not None and model is None:
        raise ValueError("effort requires model")
    effort_args = orca_probe.worker_start_effort_args(model, effort) if model is not None else []
    if existing_worktree is not None:
        if repo_key is not None or base_sha is not None:
            raise ValueError("existing_worktree is mutually exclusive with repo_key and base_sha")
        if not orca_probe.is_valid_existing_worktree_selector(existing_worktree):
            raise ValueError(f"invalid existing_worktree selector: {existing_worktree!r}")
        argv = [
            cfg.command, "orchestration", "worker-start", "--on", cfg.environment,
            "--worktree", existing_worktree, "--agent", agent,
        ]
    else:
        if agent == "opencode" and model is not None:
            raise ValueError("opencode with model requires existing_worktree selector")
        repo_selector = cfg.resolve_repo_selector(repo_key)
        if not repo_selector or not is_valid_repo_selector(repo_selector):
            raise ValueError("missing_orca_repo_selector")
        if base_sha is not None and not orca_probe.is_valid_base_sha(base_sha):
            raise ValueError(f"invalid base_sha: {base_sha!r}")
        argv = [
            cfg.command, "orchestration", "worker-start", "--on", cfg.environment,
            "--worktree", "new-child",
        ]
        if base_sha is not None:
            argv.extend(("--base-branch", base_sha))
        argv.extend(("--repo", repo_selector, "--agent", agent))
    if model is not None:
        cli_model = orca_probe.format_opencode_model(model) if agent == "opencode" else model
        argv.extend(("--model", cli_model, *effort_args))
    argv.extend(("--task-title", task_title, "--spec-file", spec_file, "--json"))
    return _assert_safe_argv(argv)


def _dispatch_verb_argv(cfg: OrcaRemoteConfig, dispatch_id: str, verb: str, tail: Sequence[str]) -> List[str]:
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    env_val, env_err = validate_environment(cfg.environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return _assert_safe_argv([
        cfg.command, "orchestration", verb, "--environment", env_val, "--dispatch", dispatch_id, *tail,
    ])


def build_worker_show_argv(cfg: OrcaRemoteConfig, dispatch_id: str) -> List[str]:
    return _dispatch_verb_argv(cfg, dispatch_id, "worker-show", ("--json",))


def build_worker_release_argv(cfg: OrcaRemoteConfig, dispatch_id: str) -> List[str]:
    return _dispatch_verb_argv(cfg, dispatch_id, "worker-release", ())


def build_worker_stop_argv(cfg: OrcaRemoteConfig, dispatch_id: str) -> List[str]:
    return _dispatch_verb_argv(cfg, dispatch_id, "worker-stop", ())


def build_remote_account_select_argv(cfg: OrcaRemoteConfig, remote_account_id: str) -> List[str]:
    """Build exact argv list (no shell) to select a Codex OAuth account on the remote-a Orca host."""
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    if not is_valid_remote_oauth_account_id(remote_account_id):
        raise ValueError(f"invalid remote_account_id: {remote_account_id!r}")
    ssh_host = cfg.oauth_select_ssh_host if cfg.oauth_select_ssh_host is not None else cfg.environment
    if not is_valid_ssh_host(ssh_host):
        raise ValueError(f"invalid oauth_select_ssh_host: {ssh_host!r}")
    return _assert_safe_argv([
        "ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", ssh_host,
        "orca", "account", "select", "--agent", "codex", "--account", remote_account_id, "--json",
    ])


def parse_remote_account_select_output(stdout: str, expected_account_id: str) -> Optional[str]:
    """Strictly verify remote ``orca account select --json`` output matches ``expected_account_id``."""
    if not is_valid_remote_oauth_account_id(expected_account_id):
        return "remote_oauth_account_select_failed"
    doc, err = _parse_bounded_json_obj(stdout)
    if err or doc is None or doc.get("ok") is not True:
        return "remote_oauth_account_select_failed"
    result = doc.get("result")
    if type(result) is not dict:
        return "remote_oauth_account_select_failed"
    active = result.get("activeAccountId")
    if type(active) is not str or active != expected_account_id:
        return "remote_oauth_account_select_failed"
    return None


def cleanup_submit(
    events: Sequence[Mapping[str, Any]], *, graph: str, node: str, attempt: int, fence: int, dispatch_id: str,
) -> Optional[Mapping[str, Any]]:
    """Find a unique remote Orca submission for this attempt in a ledger snapshot."""
    from . import dispatch

    if (not _is_valid_token(graph) or not _is_valid_token(node) or not is_valid_dispatch_id(dispatch_id)
            or type(attempt) is not int or attempt < 1 or type(fence) is not int or fence < 1):
        return None
    matches = [
        (index, event) for index, event in enumerate(events)
        if event.get("type") == "submit" and event.get("graph") == graph
        and dispatch._bound_ids(event, node, attempt, fence) and event.get("sample_ref") == dispatch_id
    ]
    if len(matches) != 1:
        return None
    index, submit = matches[0]
    if (not dispatch._is_open_submit(submit) or type(submit.get("attempt")) is not int
            or type(submit.get("fence")) is not int or submit.get("placement") != PLACEMENT
            or not isinstance(submit.get("agent"), str) or submit["agent"] not in SUPPORTED_AGENTS):
        return None
    claim_index = dispatch.latest_scheduler_claim_index(events, node)
    if claim_index >= 0:
        claim = events[claim_index]
        if (claim_index > index or claim.get("graph", graph) != graph
                or claim.get("attempt", attempt) != attempt or claim.get("fence", fence) != fence):
            return None
    return submit


def run_worker_cleanup(
    cfg: OrcaRemoteConfig, *, events: Sequence[Mapping[str, Any]], graph: str, node: str,
    attempt: int, fence: int, dispatch_id: str, verb: str, env: Mapping[str, str],
    spawn: Callable[[List[str], Dict[str, str]], Optional[int]],
) -> Tuple[Optional[int], Optional[str]]:
    """Authorize one paired cleanup and return only its exit code or a fixed failure reason."""
    if verb not in ("worker-stop", "worker-release"):
        return None, "unsupported_cleanup_verb"
    submit = cleanup_submit(events, graph=graph, node=node, attempt=attempt, fence=fence, dispatch_id=dispatch_id)
    if submit is None:
        return None, "dispatch_not_in_ledger"
    recorded_env, _ = parse_environment_binding(submit.get("reason"))
    if recorded_env is None:
        return None, "missing_recorded_orca_environment"
    if recorded_env != cfg.environment:
        return None, "orca_environment_changed"
    build = build_worker_stop_argv if verb == "worker-stop" else build_worker_release_argv
    try:
        argv = build(cfg, submit["sample_ref"])
    except ValueError:
        return None, "invalid_orca_cleanup_target"
    child_env = dict(env)
    child_env.pop("ORCA_AGENT_SESSION_ID", None)
    child_env.pop("ORCA_AGENT_SESSION_SPAWN_TOKEN", None)
    try:
        rc = spawn(argv, child_env)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, "exec_error"
    return (rc, None) if rc is None or type(rc) is int else (None, "runner_error")


def _parse_bounded_json_obj(stdout: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(stdout, str):
        return None, "invalid_orca_json"
    if len(stdout.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        return None, "output_too_large"
    text = stdout.strip()
    doc: Any = None
    if text:
        try:
            doc = json.loads(text)
        except Exception:
            doc = None
    if type(doc) is not dict:
        return None, "empty_orca_output" if not text else "invalid_orca_json"
    return doc, None


def _extract_error_code(doc: Mapping[str, Any]) -> Optional[str]:
    err_field = doc.get("error")
    if isinstance(err_field, Mapping):
        cand = err_field.get("code") or err_field.get("error")
    elif isinstance(err_field, str):
        cand = err_field
    else:
        cand = doc.get("code")
    if not isinstance(cand, str):
        return None
    norm = cand.strip()
    if _SAFE_ERR_CODE_RE.fullmatch(norm) and not exec_local._contains_sensitive_ledger_value(norm):
        return norm.lower()
    return None


def parse_submit_response(stdout: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse ``worker-start --json`` output and strictly validate ``dispatchId``."""
    doc, err = _parse_bounded_json_obj(stdout)
    if err or doc is None:
        return None, err or "invalid_orca_json"
    ok_val = doc.get("ok")
    if ok_val is False:
        code = _extract_error_code(doc)
        return None, f"orca_submit_error:{code}" if code else "orca_submit_error"
    if ok_val is not None and ok_val is not True:
        return None, "invalid_orca_json"
    if "result" in doc:
        res = doc["result"]
        if type(res) is not dict:
            return None, "invalid_orca_json"
        raw_id = res.get("dispatchId")
    else:
        raw_id = doc.get("dispatchId")
    if raw_id is None:
        return None, "missing_dispatch_id"
    if not is_valid_dispatch_id(raw_id):
        return None, "invalid_dispatch_id"
    return raw_id, None


def _error_effects_applied(doc: Mapping[str, Any]) -> bool:
    err_field = doc.get("error")
    data = err_field.get("data") if isinstance(err_field, Mapping) else None
    return (
        doc.get("effectsApplied") is True
        or (isinstance(err_field, Mapping) and err_field.get("effectsApplied") is True)
        or (isinstance(data, Mapping) and data.get("effectsApplied") is True)
    )


def _extract_seen_dispatch_id(
    stdout: str,
    stderr: str,
    doc: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    if isinstance(doc, Mapping):
        for container in (doc.get("result"), doc.get("error"), doc):
            if isinstance(container, Mapping):
                cand = container.get("dispatchId")
                if is_valid_dispatch_id(cand):
                    return cand
    found = [item for item in set(_SEEN_DISPATCH_ID_RE.findall(f"{stdout}\n{stderr}")) if is_valid_dispatch_id(item)]
    return found[0] if len(found) == 1 else None


def _classified(outcome: str, dispatch_id: Optional[str], reason: Optional[str]) -> SubmitClassification:
    return SubmitClassification(outcome, dispatch_id, reason)


def classify_submit_outcome(
    rc: Optional[int],
    stdout: str,
    stderr: str,
    run_err: Optional[str],
) -> SubmitClassification:
    """Classify worker-start result fail-closed: only proven pre-submit validation errors are rejected."""
    if run_err == "entry_exec_failed":
        return _classified("rejected", None, "orca_exec_failed")
    doc, doc_err = _parse_bounded_json_obj(stdout)
    seen_did = _extract_seen_dispatch_id(stdout, stderr, doc)
    if run_err is not None or rc is None:
        return _classified("unknown_submitted", seen_did, f"orca_submit_{run_err or 'error'}")
    dispatch_id, parse_err = parse_submit_response(stdout)
    if rc == 0:
        if parse_err is None and dispatch_id is not None:
            return _classified("submitted", dispatch_id, None)
        return _classified("unknown_submitted", seen_did, parse_err or "invalid_orca_output")
    # Killed by signal: never assume pre-submit.
    chosen = dispatch_id if is_valid_dispatch_id(dispatch_id) else seen_did
    if rc < 0:
        return _classified("unknown_submitted", chosen, f"orca_submit_signal_{-rc}")
    err_code = _extract_error_code(doc) if isinstance(doc, Mapping) else None
    has_id = bool(dispatch_id) or bool(seen_did) or bool(_SUBMISSION_ID_EVIDENCE_RE.search(f"{stdout}\n{stderr}"))
    if has_id:
        reason = f"orca_submit_nonzero_with_id:{err_code}" if err_code else "orca_submit_nonzero_with_id"
        return _classified("unknown_submitted", chosen, reason)
    if (doc_err is None and isinstance(doc, Mapping) and doc.get("ok") is False
            and not _error_effects_applied(doc) and err_code in PRE_SUBMIT_ERROR_CODES):
        return _classified("rejected", None, f"orca_submit_rejected:{err_code}")
    if err_code:
        return _classified("unknown_submitted", None, f"orca_submit_{err_code}")
    return _classified("unknown_submitted", None, f"orca_submit_exit_{rc}")


def is_non_terminal_unknown_poll(poll: WorkerPollResult) -> bool:
    """Return True when an ``unknown`` poll result is non-terminal and should be re-polled within deadline."""
    return poll.status == "unknown" and poll.reason in NON_TERMINAL_UNKNOWN_REASONS


def parse_worker_show_response(
    stdout: str,
    *,
    expected_dispatch_id: Optional[str] = None,
) -> WorkerPollResult:
    """Parse ``worker-show --json`` into normalized status (never success on unknown/unparsable/mismatched ID)."""
    doc, err = _parse_bounded_json_obj(stdout)
    if err or doc is None:
        return _poll_row("unknown", reason=err or "invalid_worker_show_json")
    if doc.get("ok") is not True:
        code = _extract_error_code(doc)
        return _poll_row("unknown", reason=f"orca_worker_show_error:{code}" if code else "orca_worker_show_not_ok")
    result = doc.get("result")
    if type(result) is not dict:
        return _poll_row("unknown", reason="invalid_worker_show_json")
    raw_did = _nested_field(result.get("dispatchId"), result.get("dispatch"), "id")
    raw_did = _nested_field(raw_did, result.get("worker"), "dispatchId")
    if raw_did is not None and not is_valid_dispatch_id(raw_did):
        return _poll_row("unknown", reason="invalid_dispatch_id")
    valid_did = raw_did if raw_did is not None else None
    if expected_dispatch_id is not None and valid_did != expected_dispatch_id:
        return _poll_row("unknown", dispatch_id=valid_did, reason="dispatch_id_mismatch")
    raw_title = result.get("taskTitle")
    if raw_title is None:
        raw_title = result.get("task_title")
    title = raw_title if isinstance(raw_title, str) and raw_title.strip() else None
    raw_state = _nested_field(result.get("state"), result.get("worker"), "state")
    norm_state = raw_state.lower() if exec_local._is_canonical_str(raw_state) else None
    raw_stage = result.get("stage")
    if isinstance(raw_stage, str) and raw_stage.strip().lower() == "server_record":
        return _poll_row("unknown", raw_state=norm_state, dispatch_id=valid_did, task_title=title, reason="server_record")
    raw_waiting = result.get("waitingOnHuman")
    if raw_waiting == "true" or (isinstance(raw_waiting, str) and _WAITING_REASON_RE.fullmatch(raw_waiting)):
        raw_waiting = True
    elif raw_waiting == "false":
        raw_waiting = False
    if raw_waiting is not None and not isinstance(raw_waiting, bool):
        is_unknown = isinstance(raw_waiting, str) and raw_waiting.strip().lower() == "unknown"
        # A settled worker in a terminal state cannot still be waiting on a human:
        # Orca structured workers report waitingOnHuman "unknown" after they exit.
        if is_unknown and norm_state in _TERMINAL_STATES and _worker_is_settled(result):
            raw_waiting = False
        else:
            wait_reason = "waiting_on_human_unknown" if is_unknown else "invalid_waiting_on_human"
            return _poll_row("unknown", raw_state=norm_state, dispatch_id=valid_did, task_title=title,
                             reason=wait_reason, liveness_allows_death=_liveness_allows_death(result))
    waiting = raw_waiting is True
    if norm_state is None:
        return _poll_row("unknown", dispatch_id=valid_did, reason="missing_worker_state")
    # succeeded + waitingOnHuman stays re-pollable; it is not a terminal needs_human exit.
    if waiting and norm_state == "succeeded":
        return _poll_row("unknown", raw_state=norm_state, waiting=True, dispatch_id=valid_did, task_title=title, reason="succeeded_waiting_on_human")
    if waiting:
        return _poll_row("needs_human", raw_state=norm_state, waiting=True, dispatch_id=valid_did, task_title=title, reason="waiting_on_human")
    status = "failed" if norm_state in _FAILED_STATES else "done" if norm_state == "succeeded" else "running"
    reason = f"orca_worker_{norm_state}" if status == "failed" else None
    return _poll_row(status, raw_state=norm_state, dispatch_id=valid_did, task_title=title,
                     reason=reason, liveness_allows_death=_liveness_allows_death(result))
