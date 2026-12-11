"""Orca supervised-worker adapter helpers for remote-a Codex and Grok execution."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from . import exec_local, orca_probe, policy, remote_adapter

PLACEMENT = "remote-a"
SUPPORTED_AGENTS: FrozenSet[str] = frozenset({"codex", "grok"})
SUBMIT_POINT = "orca_remote_worker_start_invoked"
ENV_BINDING_PREFIX = "orca_env_sha256:"

DEFAULT_POLL_INTERVAL_S = 15.0
DEFAULT_SUBMIT_TIMEOUT_S = 120.0
DEFAULT_POLL_TIMEOUT_S = 30.0
DEFAULT_COLLECT_TIMEOUT_S = 5400.0
DEFAULT_RELEASE_TIMEOUT_S = 30.0
MAX_OUTPUT_BYTES = remote_adapter.DEFAULT_MAX_OUTPUT_BYTES
MAX_LIST_PAGES = 50
MAX_TASK_LIST_RUNS = 50

DISPATCH_ID_RE = re.compile(r"^ctx_[a-z0-9]{1,64}$")
_RUN_ID_RE = re.compile(r"^run_[A-Za-z0-9_-]{1,64}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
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


@dataclass(frozen=True)
class ReconcileResult:
    found: bool
    dispatch_id: Optional[str] = None
    poll: Optional[WorkerPollResult] = None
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
    return (
        type(val) in (int, float)
        and math.isfinite(val)
        and 0 < float(val) <= max_val
    )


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
        poll_interval_s=poll_interval_s,
        timeouts=timeouts,
        base=base,
    ), None


def coerce_valid_config(raw: Any) -> Optional[OrcaRemoteConfig]:
    """Return a validated ``OrcaRemoteConfig`` or ``None`` (fail-closed)."""
    if isinstance(raw, OrcaRemoteConfig):
        return raw
    if type(raw) is dict:
        cfg, err = parse_orca_remote_config(raw, check_exec=False)
        return cfg if err is None else None
    return None


def load_orca_remote_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    check_exec: bool = False,
) -> Tuple[Optional[OrcaRemoteConfig], Optional[str]]:
    """Load and validate the ``orca`` block strictly from WORKRO_CONFIG_DIR/local-exec.json."""
    try:
        doc = exec_local._read_regular_json(
            policy.resolve_config_dir(config_dir) / "local-exec.json",
            missing_code="missing_exec_config",
            invalid_code="invalid_exec_config",
        )
    except exec_local.ExecLocalError as exc:
        return None, exc.code
    return parse_orca_remote_config(doc.get("orca"), check_exec=check_exec)


def environment_binding(environment: str) -> str:
    """Return a non-leaking SHA-256 ledger binding tag for the configured Orca environment."""
    return ENV_BINDING_PREFIX + hashlib.sha256(environment.encode("utf-8")).hexdigest()


def build_task_title(task_id: str, node_id: str, attempt_id: int) -> str:
    """Build a deterministic, secret-free Orca task title for submit and reconcile."""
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


def compose_worker_spec(
    base_prompt: str,
    *,
    branch: str,
    base_ref: str,
    identity: WorkerIdentity,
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
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return _assert_safe_argv([
        cfg.command,
        "orchestration",
        "worker-show",
        "--dispatch",
        dispatch_id,
        "--json",
    ])


def build_worker_list_argv(
    cfg: OrcaRemoteConfig,
    *,
    limit: int = 100,
    cursor: Optional[str] = None,
    full: bool = False,
) -> List[str]:
    if type(limit) is not int or not (1 <= limit <= 100):
        raise ValueError("limit must be an integer in 1..100")
    argv = [
        cfg.command,
        "orchestration",
        "worker-list",
        "--on",
        cfg.environment,
        "--limit",
        str(limit),
    ]
    if cursor is not None:
        if (
            not exec_local._is_canonical_str(cursor)
            or cursor.startswith("-")
            or any(ch.isspace() for ch in cursor)
            or len(cursor) > 512
            or exec_local._contains_secret_shape(cursor)
        ):
            raise ValueError("invalid pagination cursor")
        argv.extend(["--cursor", cursor])
    argv.append("--json")
    if full:
        argv.append("--full")
    return _assert_safe_argv(argv)


def build_task_list_argv(cfg: OrcaRemoteConfig, *, run_id: str) -> List[str]:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid run_id: {run_id!r}")
    return _assert_safe_argv([
        cfg.command,
        "orchestration",
        "task-list",
        "--run",
        run_id,
        "--json",
    ])


def build_worker_release_argv(cfg: OrcaRemoteConfig, dispatch_id: str) -> List[str]:
    if not is_valid_dispatch_id(dispatch_id):
        raise ValueError(f"invalid dispatch_id: {dispatch_id!r}")
    return _assert_safe_argv([
        cfg.command,
        "orchestration",
        "worker-release",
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


def classify_submit_outcome(
    rc: Optional[int],
    stdout: str,
    stderr: str,
    run_err: Optional[str],
) -> SubmitClassification:
    """Classify worker-start result fail-closed: only proven pre-submit validation errors are rejected."""
    if run_err == "entry_exec_failed":
        return SubmitClassification("rejected", None, "orca_exec_failed")
    if run_err is not None or rc is None:
        return SubmitClassification("unknown_submitted", None, f"orca_submit_{run_err or 'error'}")

    dispatch_id, parse_err = parse_submit_response(stdout)
    if rc == 0:
        if parse_err is None and dispatch_id is not None:
            return SubmitClassification("submitted", dispatch_id, None)
        return SubmitClassification("unknown_submitted", None, parse_err or "invalid_orca_output")

    # Killed by signal: never assume pre-submit!
    if rc < 0:
        return SubmitClassification(
            "unknown_submitted",
            dispatch_id if is_valid_dispatch_id(dispatch_id) else None,
            f"orca_submit_signal_{-rc}",
        )

    has_id_evidence = bool(dispatch_id) or bool(_SUBMISSION_ID_EVIDENCE_RE.search(f"{stdout}\n{stderr}"))
    doc, doc_err = _parse_bounded_json_obj(stdout)
    err_code = _extract_error_code(doc) if isinstance(doc, Mapping) else None
    if has_id_evidence:
        return SubmitClassification(
            "unknown_submitted",
            dispatch_id if is_valid_dispatch_id(dispatch_id) else None,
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

    raw_waiting = result.get("waitingOnHuman")
    if raw_waiting is not None and not isinstance(raw_waiting, bool):
        return WorkerPollResult(status="unknown", dispatch_id=valid_did, reason="invalid_waiting_on_human")
    waiting = raw_waiting is True

    raw_state = result.get("state")
    if raw_state is None and isinstance(result.get("worker"), Mapping):
        raw_state = result["worker"].get("state")
    if not exec_local._is_canonical_str(raw_state):
        return WorkerPollResult(status="unknown", dispatch_id=valid_did, reason="missing_worker_state")
    norm_state = raw_state.lower()

    if norm_state in _FAILED_STATES:
        return WorkerPollResult(
            status="failed",
            raw_state=norm_state,
            waiting_on_human=waiting,
            dispatch_id=valid_did,
            task_title=title,
            reason=f"orca_worker_{norm_state}",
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


def _extract_worker_list_rows(doc: Mapping[str, Any]) -> Optional[List[Mapping[str, Any]]]:
    result = doc.get("result")
    if isinstance(result, list):
        rows = result
    elif type(result) is dict:
        rows = None
        for key in ("workers", "items", "dispatches", "rows"):
            cand = result.get(key)
            if isinstance(cand, list):
                rows = cand
                break
        if rows is None:
            return None
    else:
        return None
    if any(not isinstance(row, Mapping) for row in rows):
        return None
    return rows


def _extract_next_cursor(doc: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    result = doc.get("result")
    if type(result) is not dict:
        return None, None
    raw_cursor: Any = result.get("nextCursor")
    page = result.get("page")
    if raw_cursor is None and isinstance(page, Mapping):
        if page.get("hasMore") is False:
            return None, None
        raw_cursor = page.get("nextCursor")
    if raw_cursor is None or raw_cursor == "":
        return None, None
    if (
        not exec_local._is_canonical_str(raw_cursor)
        or raw_cursor.startswith("-")
        or any(ch.isspace() for ch in raw_cursor)
        or len(raw_cursor) > 512
        or exec_local._contains_secret_shape(raw_cursor)
    ):
        return None, "invalid_cursor"
    return raw_cursor, None


def _row_task_title(row: Mapping[str, Any]) -> Optional[str]:
    for key in ("taskTitle", "task_title", "title"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    task_obj = row.get("task")
    if isinstance(task_obj, Mapping):
        val = task_obj.get("title")
        if isinstance(val, str) and val.strip():
            return val.strip()
    proj = row.get("projection")
    if isinstance(proj, Mapping):
        val = proj.get("taskTitle") or proj.get("title")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _row_dispatch_id(row: Mapping[str, Any]) -> Any:
    raw_did = row.get("dispatchId")
    if raw_did is None:
        raw_did = row.get("dispatch_id")
    if raw_did is None and isinstance(row.get("projection"), Mapping):
        raw_did = row["projection"].get("dispatchId")
    return raw_did


def _row_run_and_task_ids(row: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    run_id = row.get("runId")
    task_id = row.get("taskId")
    proj = row.get("projection")
    if isinstance(proj, Mapping):
        if run_id is None:
            run_id = proj.get("runId")
        if task_id is None:
            task_id = proj.get("taskId")
    valid_run = run_id if (isinstance(run_id, str) and _RUN_ID_RE.fullmatch(run_id)) else None
    valid_task = task_id if (isinstance(task_id, str) and _TASK_ID_RE.fullmatch(task_id)) else None
    return valid_run, valid_task


def parse_worker_list_page(
    stdout: str,
) -> Tuple[Optional[List[Mapping[str, Any]]], Optional[str], Optional[str]]:
    """Parse one page of ``worker-list --json [--full]`` returning ``(rows, next_cursor, err)``."""
    doc, err = _parse_bounded_json_obj(stdout)
    if err or doc is None:
        return None, None, err or "invalid_worker_list_json"
    if doc.get("ok") is not True:
        code = _extract_error_code(doc)
        return None, None, f"orca_worker_list_error:{code}" if code else "orca_worker_list_not_ok"
    rows = _extract_worker_list_rows(doc)
    if rows is None:
        return None, None, "invalid_worker_list_json"
    next_cursor, cur_err = _extract_next_cursor(doc)
    if cur_err:
        return None, None, cur_err
    return rows, next_cursor, None


def parse_worker_list_matches(
    stdout: str,
    *,
    task_title: str,
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Find all valid dispatchIds matching ``task_title`` directly in one ``worker-list`` page."""
    rows, _, err = parse_worker_list_page(stdout)
    if err or rows is None:
        return None, err or "invalid_worker_list_json"

    matches: List[str] = []
    seen = set()
    for row in rows:
        if _row_task_title(row) != task_title:
            continue
        raw_did = _row_dispatch_id(row)
        if not is_valid_dispatch_id(raw_did):
            return None, "invalid_dispatch_id"
        if raw_did not in seen:
            seen.add(raw_did)
            matches.append(raw_did)
    return matches, None


def parse_task_list_matches(
    stdout: str,
    *,
    task_title: str,
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Parse ``task-list --run <runId> --json`` and return task IDs matching ``task_title``."""
    doc, err = _parse_bounded_json_obj(stdout)
    if err or doc is None:
        return None, err or "invalid_task_list_json"
    if doc.get("ok") is not True:
        code = _extract_error_code(doc)
        return None, f"orca_task_list_error:{code}" if code else "orca_task_list_not_ok"
    result = doc.get("result")
    if isinstance(result, list):
        tasks = result
    elif type(result) is dict and isinstance(result.get("tasks"), list):
        tasks = result["tasks"]
    else:
        return None, "invalid_task_list_json"
    matched: List[str] = []
    for item in tasks:
        if not isinstance(item, Mapping):
            return None, "invalid_task_list_json"
        if item.get("title") != task_title:
            continue
        tid = item.get("id")
        if not isinstance(tid, str) or not _TASK_ID_RE.fullmatch(tid):
            return None, "invalid_task_id"
        if tid not in matched:
            matched.append(tid)
    return matched, None


def reconcile_by_task_title(
    cfg: OrcaRemoteConfig,
    *,
    task_title: str,
    run_cmd: Callable[[Sequence[str], float], Tuple[Optional[int], str, str, Optional[str]]],
    timeout_s: Optional[float] = None,
) -> ReconcileResult:
    """Reconcile an unknown submit via paginated worker-list (--full) + task-list/worker-show (never worker-start)."""
    eff_t = float(cfg.timeouts.poll_s if timeout_s is None else timeout_s)
    all_rows: List[Mapping[str, Any]] = []
    cursor: Optional[str] = None
    seen_cursors = set()

    for _ in range(MAX_LIST_PAGES):
        list_argv = build_worker_list_argv(cfg, cursor=cursor, full=True)
        rc, stdout, _, run_err = run_cmd(list_argv, eff_t)
        if run_err is not None or rc != 0:
            return ReconcileResult(False, None, None, f"reconcile_list_{run_err or f'exit_{rc}'}")
        rows, next_cursor, parse_err = parse_worker_list_page(stdout)
        if parse_err is not None or rows is None:
            return ReconcileResult(False, None, None, f"reconcile_{parse_err or 'invalid_list'}")
        all_rows.extend(rows)
        if next_cursor is None:
            break
        if next_cursor in seen_cursors:
            return ReconcileResult(False, None, None, "reconcile_cursor_cycle")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        return ReconcileResult(False, None, None, "reconcile_page_limit")

    matches: List[str] = []
    seen_dids = set()
    run_ids: List[str] = []
    seen_runs = set()
    rows_by_task: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}

    for row in all_rows:
        inline_title = _row_task_title(row)
        if inline_title is not None:
            if inline_title == task_title:
                raw_did = _row_dispatch_id(row)
                if not is_valid_dispatch_id(raw_did):
                    return ReconcileResult(False, None, None, "reconcile_invalid_dispatch_id")
                if raw_did not in seen_dids:
                    seen_dids.add(raw_did)
                    matches.append(raw_did)
            continue
        rid, tid = _row_run_and_task_ids(row)
        if rid and tid:
            rows_by_task.setdefault((rid, tid), []).append(row)
            if rid not in seen_runs:
                seen_runs.add(rid)
                run_ids.append(rid)

    # Real Orca worker-list omits taskTitle; resolve via task-list --run <runId> --json -> taskId -> dispatchId.
    if not matches and run_ids:
        if len(run_ids) > MAX_TASK_LIST_RUNS:
            return ReconcileResult(False, None, None, "reconcile_run_limit")
        for rid in run_ids:
            t_argv = build_task_list_argv(cfg, run_id=rid)
            t_rc, t_out, _, t_err = run_cmd(t_argv, eff_t)
            if t_err is not None or t_rc != 0:
                return ReconcileResult(False, None, None, f"reconcile_task_list_{t_err or f'exit_{t_rc}'}")
            matched_tids, t_parse_err = parse_task_list_matches(t_out, task_title=task_title)
            if t_parse_err is not None or matched_tids is None:
                return ReconcileResult(False, None, None, f"reconcile_{t_parse_err or 'invalid_task_list'}")
            for tid in matched_tids:
                for row in rows_by_task.get((rid, tid), ()):
                    raw_did = _row_dispatch_id(row)
                    if not is_valid_dispatch_id(raw_did):
                        return ReconcileResult(False, None, None, "reconcile_invalid_dispatch_id")
                    if raw_did not in seen_dids:
                        seen_dids.add(raw_did)
                        matches.append(raw_did)

    if not matches:
        return ReconcileResult(False, None, None, "reconcile_not_found")
    if len(matches) > 1:
        return ReconcileResult(False, None, None, "reconcile_ambiguous")

    dispatch_id = matches[0]
    show_argv = build_worker_show_argv(cfg, dispatch_id)
    show_rc, show_out, _, show_err = run_cmd(show_argv, eff_t)
    if show_err is not None or show_rc != 0:
        return ReconcileResult(
            True,
            dispatch_id,
            WorkerPollResult("unknown", dispatch_id=dispatch_id, reason=f"orca_poll_{show_err or f'exit_{show_rc}'}"),
            None,
        )
    poll = parse_worker_show_response(show_out, expected_dispatch_id=dispatch_id)
    return ReconcileResult(True, dispatch_id, poll, None)
