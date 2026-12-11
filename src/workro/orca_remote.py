"""Orca supervised-worker adapter helpers for remote-a Codex and Grok execution."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shutil
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from . import exec_local, orca_probe, policy, remote_adapter

PLACEMENT = "remote-a"
SUPPORTED_AGENTS: FrozenSet[str] = frozenset({"codex", "grok"})
SUBMIT_POINT = "orca_remote_worker_start_invoked"
REVIEW_VERDICT_FILE = ".workro-review-verdict.json"
ENV_RECORD_PREFIX = "orca_env:"

DEFAULT_POLL_INTERVAL_S = 15.0
DEFAULT_SUBMIT_TIMEOUT_S = 120.0
DEFAULT_POLL_TIMEOUT_S = 30.0
DEFAULT_COLLECT_TIMEOUT_S = 5400.0
DEFAULT_RELEASE_TIMEOUT_S = 30.0
MAX_OUTPUT_BYTES = remote_adapter.DEFAULT_MAX_OUTPUT_BYTES

DISPATCH_ID_RE = re.compile(r"^ctx_[a-z0-9]{1,64}$")
_CMD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REPO_NAME_SELECTOR_RE = re.compile(r"^name:[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_BLOCKED_CMDS = frozenset({
    "", "env", "sh", "bash", "zsh", "dash", "ash", "ksh", "csh", "tcsh", "fish", "python", "python3",
})
PRE_SUBMIT_ERROR_CODES: FrozenSet[str] = orca_probe.PRE_SUBMIT_ERROR_CODES | frozenset({
    "invalid_repo",
    "environment_not_found",
    "invalid_environment",
    "unknown_environment",
    "invalid_task_title",
    "spec_file_not_found",
})
_ALLOWED_ORCA_KEYS = frozenset({
    "enabled",
    "command",
    "environment",
    "repo_selector",
    "repo_selectors",
    "agents",
    "worker_identity",
    "poll_interval_s",
    "timeouts",
    "base",
})
_ALLOWED_TIMEOUT_KEYS = frozenset({"submit_s", "poll_s", "collect_s", "release_s"})
_ALLOWED_IDENTITY_KEYS = frozenset({"name", "email"})
_SUBMISSION_ID_EVIDENCE_RE = re.compile(
    r'(?i)(?:["\']|\b)(?:dispatch[_-]?id|terminal(?:[_-]?id)?|run[_-]?id|session[_-]?id)["\']?\s*[:=]\s*'
    r'(?!(?:null|none)\b|""(?![^"])|\'\'(?![^\'])|[,}\]]|$)\S'
)
_FAILED_STATES = frozenset({"failed", "cancelled", "abandoned"})
NON_TERMINAL_UNKNOWN_REASONS: FrozenSet[str] = frozenset({
    "server_record",
    "waiting_on_human_unknown",
    "invalid_waiting_on_human",
    "succeeded_waiting_on_human",
})
_SAFE_ERR_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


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


@dataclass(frozen=True)
class SubmitClassification:
    outcome: str  # "submitted" | "rejected" | "unknown_submitted"
    dispatch_id: Optional[str] = None
    reason: Optional[str] = None


def _is_valid_token(val: Any) -> bool:
    return (
        exec_local._is_canonical_str(val)
        and ".." not in val
        and not val.startswith("-")
        and not any(ch.isspace() for ch in val)
        and not exec_local._contains_secret_shape(val)
    )


def _is_positive_finite(val: Any, *, max_val: float) -> bool:
    if type(val) is int:
        return 0 < val <= max_val
    if type(val) is float:
        return math.isfinite(val) and 0 < val <= max_val
    return False


def _is_blocked_launcher_name(name: str) -> bool:
    low = name.lower()
    return low in _BLOCKED_CMDS or bool(re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", low))


def is_valid_dispatch_id(raw: Any) -> bool:
    """Validate Orca dispatchId strictly against ``ctx_[a-z0-9]+``."""
    return isinstance(raw, str) and bool(DISPATCH_ID_RE.fullmatch(raw))


def validate_command(raw: Any, *, check_exec: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """Validate Orca CLI command name or absolute executable path from config."""
    if raw is None or raw == "":
        return None, "missing_orca_command"
    if not exec_local._is_canonical_str(raw) or any(ch.isspace() for ch in raw):
        return None, "invalid_orca_command"
    if raw.startswith("-") or ".." in raw or "\\" in raw or exec_local._contains_secret_shape(raw):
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
    if (
        not _is_valid_token(raw)
        or not _ENV_NAME_RE.fullmatch(raw)
        or raw.lower() == "local"
        or exec_local._contains_sensitive_ledger_value(raw)
    ):
        return None, "invalid_orca_environment"
    return raw, None


def is_valid_repo_selector(raw: Any) -> bool:
    if not _is_valid_token(raw):
        return False
    if orca_probe.is_valid_repo_selector(raw):
        return True
    if _REPO_NAME_SELECTOR_RE.fullmatch(raw) and "//" not in raw:
        return True
    return False


def validate_worker_identity(raw: Any) -> Tuple[Optional[WorkerIdentity], Optional[str]]:
    if raw is None:
        return None, "missing_orca_worker_identity"
    if type(raw) is not dict:
        return None, "invalid_orca_worker_identity"
    if set(raw.keys()) != _ALLOWED_IDENTITY_KEYS:
        return None, "invalid_orca_worker_identity"
    name = raw.get("name")
    email = raw.get("email")
    if (
        not exec_local._is_canonical_str(name)
        or len(name) > 120
        or any(ch in name for ch in ("<", ">", "\n", "\r", "\x00"))
        or exec_local._contains_secret_shape(name)
    ):
        return None, "invalid_orca_worker_identity"
    if (
        not exec_local._is_canonical_str(email)
        or any(ch.isspace() for ch in email)
        or not _EMAIL_RE.fullmatch(email)
        or exec_local._contains_secret_shape(email)
    ):
        return None, "invalid_orca_worker_identity"
    return WorkerIdentity(name=name, email=email), None


def validate_timeouts(raw: Any) -> Tuple[Optional[OrcaTimeouts], Optional[str]]:
    if raw is None:
        return OrcaTimeouts(), None
    if type(raw) is not dict or not set(raw.keys()).issubset(_ALLOWED_TIMEOUT_KEYS):
        return None, "invalid_orca_timeouts"
    vals: Dict[str, float] = {
        "submit_s": DEFAULT_SUBMIT_TIMEOUT_S,
        "poll_s": DEFAULT_POLL_TIMEOUT_S,
        "collect_s": DEFAULT_COLLECT_TIMEOUT_S,
        "release_s": DEFAULT_RELEASE_TIMEOUT_S,
    }
    max_by_key = {
        "submit_s": 3600.0,
        "poll_s": 3600.0,
        "collect_s": 86400.0,
        "release_s": 3600.0,
    }
    for key, val in raw.items():
        if not _is_positive_finite(val, max_val=max_by_key[key]):
            return None, "invalid_orca_timeouts"
        vals[key] = float(val)
    return OrcaTimeouts(**vals), None


def parse_orca_remote_config(
    raw: Any,
    *,
    check_exec: bool = False,
) -> Tuple[Optional[OrcaRemoteConfig], Optional[str]]:
    """Strictly validate an ``orca`` config block from ``local-exec.json``."""
    if raw is None:
        return None, "missing_orca_config"
    if type(raw) is not dict:
        return None, "invalid_orca_config"
    if not set(raw.keys()).issubset(_ALLOWED_ORCA_KEYS):
        return None, "invalid_orca_config"

    raw_enabled = raw.get("enabled", False)
    if type(raw_enabled) is not bool:
        return None, "invalid_orca_enabled"
    enabled = raw_enabled

    command, cmd_err = validate_command(raw.get("command"), check_exec=check_exec)
    if cmd_err or command is None:
        return None, cmd_err

    environment, env_err = validate_environment(raw.get("environment"))
    if env_err or environment is None:
        return None, env_err

    raw_single_sel = raw.get("repo_selector")
    single_sel: Optional[str] = None
    if raw_single_sel is not None:
        if not is_valid_repo_selector(raw_single_sel):
            return None, "invalid_orca_repo_selector"
        single_sel = raw_single_sel

    raw_sel_map = raw.get("repo_selectors")
    sel_map: Dict[str, str] = {}
    if raw_sel_map is not None:
        if type(raw_sel_map) is not dict:
            return None, "invalid_orca_repo_selector"
        for repo_key, sel_val in raw_sel_map.items():
            if (
                not exec_local._is_canonical_str(repo_key)
                or ".." in repo_key
                or not exec_local._REPO_KEY_RE.match(repo_key)
                or not is_valid_repo_selector(sel_val)
            ):
                return None, "invalid_orca_repo_selector"
            sel_map[repo_key] = sel_val

    if single_sel is None and not sel_map:
        return None, "missing_orca_repo_selector"

    raw_agents = raw.get("agents")
    if raw_agents is None:
        return None, "missing_orca_agents"
    if type(raw_agents) is not list or not raw_agents:
        return None, "invalid_orca_agents"
    agents_set = set()
    for item in raw_agents:
        if not isinstance(item, str) or item not in SUPPORTED_AGENTS or item in agents_set:
            return None, "invalid_orca_agents"
        agents_set.add(item)

    identity, id_err = validate_worker_identity(raw.get("worker_identity"))
    if id_err or identity is None:
        return None, id_err

    raw_poll = raw.get("poll_interval_s")
    if raw_poll is None:
        poll_interval_s = DEFAULT_POLL_INTERVAL_S
    elif not _is_positive_finite(raw_poll, max_val=3600.0):
        return None, "invalid_orca_poll_interval"
    else:
        poll_interval_s = float(raw_poll)

    timeouts, to_err = validate_timeouts(raw.get("timeouts"))
    if to_err or timeouts is None:
        return None, to_err

    raw_base = raw.get("base")
    base: Optional[str] = None
    if raw_base is not None:
        if not _is_valid_token(raw_base):
            return None, "invalid_orca_base"
        base = raw_base

    return OrcaRemoteConfig(
        command=command,
        environment=environment,
        repo_selector=single_sel,
        repo_selectors=sel_map,
        agents=frozenset(agents_set),
        worker_identity=identity,
        enabled=enabled,
        poll_interval_s=poll_interval_s,
        timeouts=timeouts,
        base=base,
    ), None


def coerce_valid_config(raw: Any) -> Optional[OrcaRemoteConfig]:
    """Return a validated, enabled ``OrcaRemoteConfig`` or ``None`` (fail-closed)."""
    if isinstance(raw, OrcaRemoteConfig):
        return raw if raw.enabled else None
    if type(raw) is dict:
        cfg, err = parse_orca_remote_config(raw, check_exec=False)
        return cfg if (err is None and cfg is not None and cfg.enabled) else None
    return None


def load_orca_remote_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    check_exec: bool = False,
) -> Tuple[Optional[OrcaRemoteConfig], Optional[str]]:
    """Load and validate the ``orca`` block strictly from WORKRO_CONFIG_DIR/local-exec.json.

    Requires ``"enabled": true`` (default false); otherwise returns ``(None, "remote_a_orca_unconfigured")``.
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
    """Persist the validated Orca environment name and attempt-task flag without suffix collision.

    Uses ``;`` and ``=`` delimiters which are forbidden by ``_ENV_NAME_RE``, so no valid
    environment name (including names ending in ``:attempt_task``) can ever collide.
    """
    env_val, err = validate_environment(environment)
    if err or env_val is None:
        raise ValueError(f"invalid Orca environment: {environment!r}")
    if type(attempt_id) is not int or attempt_id < 1:
        raise ValueError("attempt_id must be a positive integer")
    flag = "1" if attempt_id > 1 else "0"
    return f"{ENV_RECORD_PREFIX}{env_val};attempt_task={flag}"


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
    if not isinstance(raw, str) or not raw:
        return None, False
    if not raw.startswith(ENV_RECORD_PREFIX):
        return None, False
    body = raw[len(ENV_RECORD_PREFIX):]
    if ";" in body:
        env_raw, flag = body.split(";", 1)
        if flag == "attempt_task=0":
            is_attempt_task = False
        elif flag == "attempt_task=1":
            is_attempt_task = True
        else:
            return None, False
    else:
        env_raw = body
        is_attempt_task = False
    env_val, err = validate_environment(env_raw)
    if err or env_val is None:
        return None, False
    return env_val, is_attempt_task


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
    if type(attempt_id) is not int or attempt_id < 1:
        raise ValueError("attempt_id must be a positive integer")
    title = f"workro:{task_id}:{node_id}:a{attempt_id}"
    if exec_local._contains_secret_shape(title):
        raise ValueError("secret shape in task title")
    return title


def review_verdict_instructions(repo: str, writer_branch: str, tip: str, base_ref: str) -> str:
    """#70 review delivery: strict 5-key verdict committed on the writer tip."""
    return "\n".join([
        "For this review, the delivery instructions here override any verdict path in the task spec.",
        f"- Fetch the writer branch `refs/heads/{writer_branch}` from origin and review immutable tip `{tip}` against `{base_ref}`.",
        f"- Write `{REVIEW_VERDICT_FILE}` with exactly five JSON keys: `repo` ({repo}), `base` ({base_ref}), `tip` ({tip}), `diff_sha256`, and `verdict`.",
        f"- Hash the UTF-8 output of `git -c core.quotepath=off diff --no-color --no-ext-diff {base_ref}..{tip}` with SHA-256.",
        "- Use `approve` for a passing verdict or put the rejection findings in the verdict string.",
        f"- Make a single commit directly on `{tip}` adding only `{REVIEW_VERDICT_FILE}`, then push it to the verdict branch above.",
    ])


def compose_worker_spec(
    base_prompt: str,
    *,
    branch: str,
    base_ref: str,
    identity: WorkerIdentity,
    review: Optional[Tuple[str, str, str]] = None,
) -> str:
    """Append remote-a Orca git identity, branch push, and final SHA instructions to the spec."""
    if not exec_local._is_canonical_str(branch) or not branch.startswith("workro/") or any(ch.isspace() for ch in branch):
        raise ValueError(f"invalid target branch: {branch!r}")
    if not _is_valid_token(base_ref):
        raise ValueError(f"invalid base_ref: {base_ref!r}")
    footer = "\n".join([
        "---",
        "Remote Orca Worker Git & Delivery Instructions:",
        f"- Base ref/commit: {base_ref}",
        f"- Commit as neutral git identity (author and committer): {identity.name} <{identity.email}>",
        f"  (git config user.name \"{identity.name}\" && git config user.email \"{identity.email}\")",
        f"- Push ONLY branch `{branch}` to `origin` (`git push origin HEAD:refs/heads/{branch}`). Never push any other branch or tag.",
        "- End your final report with the exact pushed commit SHA (`pushed_sha: <40-hex-sha>`).",
    ])
    if review is not None:
        repo, writer_branch, tip = review
        footer += "\n" + review_verdict_instructions(repo, writer_branch, tip, base_ref)
    return f"{base_prompt.rstrip()}\n\n{footer}\n"


def _assert_safe_argv(argv: Sequence[str]) -> List[str]:
    out = list(argv)
    if any(not isinstance(arg, str) or "\x00" in arg or exec_local._contains_secret_shape(arg) for arg in out):
        raise ValueError("secret_in_argv")
    return out


def build_worker_start_argv(
    cfg: OrcaRemoteConfig,
    *,
    repo_key: str,
    agent: str,
    task_title: str,
    spec_file: str,
    model: Optional[str] = None,
) -> List[str]:
    """Build exact argv list (no shell) for remote-a ``orca orchestration worker-start``."""
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    if agent not in SUPPORTED_AGENTS or agent not in cfg.agents:
        raise ValueError(f"unsupported or unconfigured remote-a Orca agent: {agent!r}")
    repo_selector = cfg.resolve_repo_selector(repo_key)
    if not repo_selector or not is_valid_repo_selector(repo_selector):
        raise ValueError("missing_orca_repo_selector")
    if not exec_local._is_canonical_str(task_title) or task_title.startswith("-") or any(ch in task_title for ch in ("\n", "\r", "\x00")):
        raise ValueError("invalid task_title")
    if not exec_local._is_canonical_str(spec_file) or not os.path.isabs(spec_file) or ".." in Path(spec_file).parts:
        raise ValueError("spec_file must be a clean absolute path")
    if model is not None and not _is_valid_token(model):
        raise ValueError(f"invalid model: {model!r}")

    argv = [
        cfg.command,
        "orchestration",
        "worker-start",
        "--on",
        cfg.environment,
        "--worktree",
        "new-child",
        "--repo",
        repo_selector,
        "--agent",
        agent,
    ]
    if model is not None:
        argv.extend(["--model", model])
    argv.extend([
        "--task-title",
        task_title,
        "--spec-file",
        spec_file,
        "--json",
    ])
    return _assert_safe_argv(argv)


def build_worker_show_argv(cfg: OrcaRemoteConfig, dispatch_id: str) -> List[str]:
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    env_val, env_err = validate_environment(cfg.environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return _assert_safe_argv([
        cfg.command,
        "orchestration",
        "worker-show",
        "--environment",
        env_val,
        "--dispatch",
        dispatch_id,
        "--json",
    ])


def build_worker_release_argv(cfg: OrcaRemoteConfig, dispatch_id: str) -> List[str]:
    if not cfg.enabled:
        raise ValueError("remote_a_orca_unconfigured")
    env_val, env_err = validate_environment(cfg.environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return _assert_safe_argv([
        cfg.command,
        "orchestration",
        "worker-release",
        "--environment",
        env_val,
        "--dispatch",
        dispatch_id,
    ])


def _parse_bounded_json_obj(stdout: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(stdout, str):
        return None, "invalid_orca_json"
    if len(stdout.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        return None, "output_too_large"
    text = stdout.strip()
    if not text:
        return None, "empty_orca_output"
    try:
        doc = json.loads(text)
    except Exception:
        return None, "invalid_orca_json"
    if type(doc) is not dict:
        return None, "invalid_orca_json"
    return doc, None


def _extract_error_code(doc: Mapping[str, Any]) -> Optional[str]:
    err_field = doc.get("error")
    if isinstance(err_field, Mapping):
        cand = err_field.get("code") or err_field.get("error")
    elif isinstance(err_field, str):
        cand = err_field
    else:
        cand = doc.get("code")
    if isinstance(cand, str):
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
    if doc.get("effectsApplied") is True:
        return True
    err_field = doc.get("error")
    if isinstance(err_field, Mapping):
        if err_field.get("effectsApplied") is True:
            return True
        data = err_field.get("data")
        if isinstance(data, Mapping) and data.get("effectsApplied") is True:
            return True
    return False


_SEEN_DISPATCH_ID_RE = re.compile(r"(?<![A-Za-z0-9_])(ctx_[a-z0-9]+)(?![A-Za-z0-9_])")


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
    found = [d for d in set(_SEEN_DISPATCH_ID_RE.findall(f"{stdout}\n{stderr}")) if is_valid_dispatch_id(d)]
    return found[0] if len(found) == 1 else None


def classify_submit_outcome(
    rc: Optional[int],
    stdout: str,
    stderr: str,
    run_err: Optional[str],
) -> SubmitClassification:
    """Classify worker-start result fail-closed: only proven pre-submit validation errors are rejected."""
    if run_err == "entry_exec_failed":
        return SubmitClassification("rejected", None, "orca_exec_failed")
    doc, doc_err = _parse_bounded_json_obj(stdout)
    seen_did = _extract_seen_dispatch_id(stdout, stderr, doc)
    if run_err is not None or rc is None:
        return SubmitClassification("unknown_submitted", seen_did, f"orca_submit_{run_err or 'error'}")

    dispatch_id, parse_err = parse_submit_response(stdout)
    if rc == 0:
        if parse_err is None and dispatch_id is not None:
            return SubmitClassification("submitted", dispatch_id, None)
        return SubmitClassification("unknown_submitted", seen_did, parse_err or "invalid_orca_output")

    # Killed by signal: never assume pre-submit!
    if rc < 0:
        return SubmitClassification(
            "unknown_submitted",
            dispatch_id if is_valid_dispatch_id(dispatch_id) else seen_did,
            f"orca_submit_signal_{-rc}",
        )

    has_id_evidence = bool(dispatch_id) or bool(seen_did) or bool(_SUBMISSION_ID_EVIDENCE_RE.search(f"{stdout}\n{stderr}"))
    err_code = _extract_error_code(doc) if isinstance(doc, Mapping) else None
    if has_id_evidence:
        return SubmitClassification(
            "unknown_submitted",
            dispatch_id if is_valid_dispatch_id(dispatch_id) else seen_did,
            f"orca_submit_nonzero_with_id:{err_code}" if err_code else "orca_submit_nonzero_with_id",
        )
    if (
        doc_err is None
        and isinstance(doc, Mapping)
        and doc.get("ok") is False
        and not _error_effects_applied(doc)
        and err_code in PRE_SUBMIT_ERROR_CODES
    ):
        return SubmitClassification("rejected", None, f"orca_submit_rejected:{err_code}")

    if err_code:
        return SubmitClassification("unknown_submitted", None, f"orca_submit_{err_code}")
    return SubmitClassification("unknown_submitted", None, f"orca_submit_exit_{rc}")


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
        return WorkerPollResult(status="unknown", reason=err or "invalid_worker_show_json")
    if doc.get("ok") is not True:
        code = _extract_error_code(doc)
        return WorkerPollResult(
            status="unknown",
            reason=f"orca_worker_show_error:{code}" if code else "orca_worker_show_not_ok",
        )
    result = doc.get("result")
    if type(result) is not dict:
        return WorkerPollResult(status="unknown", reason="invalid_worker_show_json")

    raw_did = result.get("dispatchId")
    if raw_did is None and isinstance(result.get("dispatch"), Mapping):
        raw_did = result["dispatch"].get("id")
    if raw_did is None and isinstance(result.get("worker"), Mapping):
        raw_did = result["worker"].get("dispatchId")
    valid_did: Optional[str] = None
    if raw_did is not None:
        if not is_valid_dispatch_id(raw_did):
            return WorkerPollResult(status="unknown", reason="invalid_dispatch_id")
        valid_did = raw_did
    if expected_dispatch_id is not None and valid_did != expected_dispatch_id:
        return WorkerPollResult(status="unknown", dispatch_id=valid_did, reason="dispatch_id_mismatch")

    raw_title = result.get("taskTitle")
    if raw_title is None:
        raw_title = result.get("task_title")
    title = raw_title if isinstance(raw_title, str) and raw_title.strip() else None

    raw_state = result.get("state")
    if raw_state is None and isinstance(result.get("worker"), Mapping):
        raw_state = result["worker"].get("state")
    norm_state = raw_state.lower() if exec_local._is_canonical_str(raw_state) else None

    raw_stage = result.get("stage")
    if isinstance(raw_stage, str) and raw_stage.strip().lower() == "server_record":
        return WorkerPollResult(
            status="unknown",
            raw_state=norm_state,
            waiting_on_human=False,
            dispatch_id=valid_did,
            task_title=title,
            reason="server_record",
        )

    raw_waiting = result.get("waitingOnHuman")
    if raw_waiting is not None and not isinstance(raw_waiting, bool):
        wait_reason = (
            "waiting_on_human_unknown"
            if isinstance(raw_waiting, str) and raw_waiting.strip().lower() == "unknown"
            else "invalid_waiting_on_human"
        )
        return WorkerPollResult(
            status="unknown",
            raw_state=norm_state,
            waiting_on_human=False,
            dispatch_id=valid_did,
            task_title=title,
            reason=wait_reason,
        )
    waiting = raw_waiting is True

    if norm_state is None:
        return WorkerPollResult(status="unknown", dispatch_id=valid_did, reason="missing_worker_state")

    # Success contradicted by waitingOnHuman is not a terminal needs_human exit.
    # The collector re-polls non-terminal unknown until the flag clears or the deadline hits.
    if waiting and norm_state == "succeeded":
        return WorkerPollResult(
            status="unknown",
            raw_state=norm_state,
            waiting_on_human=True,
            dispatch_id=valid_did,
            task_title=title,
            reason="succeeded_waiting_on_human",
        )
    if waiting:
        return WorkerPollResult(
            status="needs_human",
            raw_state=norm_state,
            waiting_on_human=True,
            dispatch_id=valid_did,
            task_title=title,
            reason="waiting_on_human",
        )
    if norm_state in _FAILED_STATES:
        return WorkerPollResult(
            status="failed",
            raw_state=norm_state,
            waiting_on_human=False,
            dispatch_id=valid_did,
            task_title=title,
            reason=f"orca_worker_{norm_state}",
        )
    if norm_state == "succeeded":
        return WorkerPollResult(
            status="done",
            raw_state=norm_state,
            waiting_on_human=False,
            dispatch_id=valid_did,
            task_title=title,
            reason=None,
        )
    return WorkerPollResult(
        status="running",
        raw_state=norm_state,
        waiting_on_human=False,
        dispatch_id=valid_did,
        task_title=title,
        reason=None,
    )
