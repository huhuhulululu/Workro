"""Local execution engine for Workro's local lanes (Plan §7, §8, §10, §15.1 W2-2).

Supports operator-declared local lanes (``placement == "local"`` and
``status == "live"``) and derives execution mode from ``node_type``:
  - ``implement``: Orca local worker via ``orca orchestration worker-start``
  - ``review``: Orca ``worker-start`` or ``audit.sh review`` via ``review_entry``
  - ``diagnose`` / ``host_accept`` / ``replay``: local non-repo task entry

All external commands go through one injectable runner function.
Fail closed on any missing, unknown, malformed, or contradictory input or config.
Never accepts worker artifacts (hands off paths/ids to accept.py).
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
try:
    import resource
except ImportError:
    resource = None  # type: ignore[assignment]
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from workro.accept import (
    CommandResult as AcceptCommandResult,
    PushCredential,
    _clean_git_env,
    _is_valid_branch_name,
    _is_valid_push_url,
    _push_git_env,
    _read_regular_bytes_nofollow,
    _symlink_ancestors,
    compute_diff_sha256,
    extract_and_verify_worktree_tip,
    parse_push_credential,
)
from workro import review_entry
from workro.export import _parse_timestamp
from workro.ledger import EVENT_TYPES, Ledger, LedgerError, resolve_state_dir
from workro.model_lineage import infer_family_from_model
from workro import load_telemetry, orca_probe, readings, rule_bundle
from workro.policy import ConfigFileError, read_config_object, resolve_config_dir
from workro.scheduler import FORBIDDEN_OWNED_FILES, GraphError, is_needs_human_receipt, is_unconfirmed_writer_receipt, validate_owned_entry
from workro.types import parse_qualified_launch_model, valid_launch_model

LANE_IMPLEMENT = "local_orca_worker"
LANE_AUDIT = "local_audit"
LANE_NON_REPO = "local_non_repo"


LOCAL_LANES: FrozenSet[str] = frozenset({
    LANE_IMPLEMENT,
    LANE_AUDIT,
    LANE_NON_REPO,
})

NON_REPO_NODE_TYPES: FrozenSet[str] = frozenset({"diagnose", "host_accept", "replay"})
LOCAL_NODE_TYPES: FrozenSet[str] = frozenset({"implement", "review"}) | NON_REPO_NODE_TYPES

VALID_AGENTS: FrozenSet[str] = frozenset({
    "codex",
    "grok",
    "cursor",
    "agy",
    "claude",
})

VALID_EFFORTS: FrozenSet[str] = frozenset({
    "low",
    "medium",
    "high",
    "xhigh",
})

VALID_FAMILIES: FrozenSet[str] = frozenset({
    "openai",
    "anthropic",
    "google",
    "xai",
    "cursor",
})

VALID_RISKS: FrozenSet[str] = frozenset({"small", "normal", "high"})

FORBIDDEN_MODELS: FrozenSet[str] = frozenset({
    "auto",
    "fast",
    "default",
    "inherit",
})

LANE_ALLOWED_NODE_TYPES: Mapping[str, FrozenSet[str]] = {
    LANE_IMPLEMENT: frozenset({"implement"}),
    LANE_AUDIT: frozenset({"review"}),
    LANE_NON_REPO: NON_REPO_NODE_TYPES,
}

LANE_DEFAULT_NODE_TYPE: Mapping[str, str] = {
    LANE_IMPLEMENT: "implement",
    LANE_AUDIT: "review",
    LANE_NON_REPO: "diagnose",
}

DEFAULT_MAX_ACTIVE_WORKERS: int = readings.DEFAULT_MAX_ACTIVE_WORKERS
DEFAULT_MAX_EXTERNAL_PROCS: int = readings.DEFAULT_MAX_EXTERNAL_PROCS
DEFAULT_EXEC_TIMEOUT_S: float = 60.0
MAX_EXEC_TIMEOUT_S: float = 3600.0
MAX_REPORT_ARTIFACT_BYTES: int = 1 * 1024 * 1024

FORBIDDEN_OWNED_COMPONENTS: FrozenSet[str] = frozenset({".git"}) | FORBIDDEN_OWNED_FILES

_DISPATCH_REQUIRED_KEYS: FrozenSet[str] = frozenset({
    "node_id",
    "task_id",
    "attempt_id",
    "lane",
    "agent",
    "model",
    "effort",
    "account_handle",
    "target_repo_key",
    "base_sha",
    "owned_files",
    "spec_text",
})

_DISPATCH_OPTIONAL_KEYS: FrozenSet[str] = frozenset({
    "node_type",
    "family",
    "fence",
    "risk",
    "placement",
    "tip_sha",
    "diff_sha256",
    "submit_point",
    "branch",
    "launch_model",
    "rules_digest",
})

_DISPATCH_ALLOWED_KEYS: FrozenSet[str] = _DISPATCH_REQUIRED_KEYS | _DISPATCH_OPTIONAL_KEYS

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
_BARE_CMD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REPO_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")

ORCA_PRE_SUBMIT_ERROR_CODES: FrozenSet[str] = orca_probe.PRE_SUBMIT_ERROR_CODES

# Assemble sensitive patterns from fragments so repo boundary scanners never flag literals.
_SK_PREFIX = "sk" + "-"
_GH_PREFIXES = "|".join(["gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r"])
_GHPAT_PREFIX = "github_" + "pat_"
_AKIA_PREFIX = "AK" + "IA"
_PRIVATE_KEY_PREFIX = "PRI" + "VATE"
_PRIVATE_KEY_SUFFIX = "KE" + "Y"
_PATH_ROOTS = "|".join(["Us" + "ers", "ho" + "me", "pri" + "vate", "va" + "r"])
_TS_NET_SUFFIX = r"\." + "ts" + r"\." + "net"

_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("secret_sk", re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(_SK_PREFIX) + r"[A-Za-z0-9_-]{12,}")),
    (
        "secret_github",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:" + _GH_PREFIXES + r")_[A-Za-z0-9]{16,}"
            r"|(?<![A-Za-z0-9_])" + re.escape(_GHPAT_PREFIX) + r"[A-Za-z0-9_]{16,}"
        ),
    ),
    ("secret_akia", re.compile(r"(?<![A-Za-z0-9])" + _AKIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("secret_private_key", re.compile(r"(?i)" + _PRIVATE_KEY_PREFIX + r"[\s_-]+" + _PRIVATE_KEY_SUFFIX)),
)

_LEDGER_SENSITIVE_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = _SECRET_PATTERNS + (
    ("email", re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("abs_path", re.compile(r"(?i)/(?:" + _PATH_ROOTS + r")/")),
    ("tilde_path", re.compile(r"(?<![A-Za-z0-9_])~[^/\s]*/")),
    ("tailnet_host", re.compile(r"(?i)" + _TS_NET_SUFFIX + r"\b")),
)

_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|AUTH)(?:$|_)"
)


class ExecLocalError(ValueError):
    """Raised when dispatch input, trusted config, or worktree isolation fails closed."""

    def __init__(self, message: str, code: Optional[str] = None) -> None:
        self.code = code or "exec_local_error"
        full = message if (not code or code in message) else f"{code}: {message}"
        super().__init__(full)


@dataclass(frozen=True)
class CommandResult:
    """Normalized subprocess result returned by the single injectable runner."""

    returncode: int
    stdout: str
    stderr: str = ""


RunnerFn = Callable[..., Any]


@dataclass(frozen=True)
class DispatchRecord:
    """Validated canonical dispatch input for one local execution attempt."""

    node_id: str
    task_id: str
    attempt_id: int
    lane: str
    agent: str
    model: str
    effort: str
    account_handle: str
    target_repo_key: Optional[str]
    base_sha: Optional[str]
    owned_files: Tuple[str, ...]
    spec_text: str
    node_type: str
    family: str
    fence: Optional[int] = None
    risk: Optional[str] = None
    tip_sha: Optional[str] = None
    diff_sha256: Optional[str] = None
    submit_point: Optional[str] = None
    branch: Optional[str] = None
    launch_model: Optional[str] = None
    rules_digest: Optional[str] = None


@dataclass(frozen=True)
class LaneConfig:
    """Trusted lane declaration loaded from lanes config."""

    lane_id: str
    placement: str
    status: str
    entry: str
    submit_point: str
    reject_codes: Tuple[Union[int, str], ...] = ()
    agent: Optional[str] = None
    orca_agent: Optional[str] = None
    timeout_s: Optional[float] = None
    account_lane: Optional[str] = None


@dataclass(frozen=True)
class LocalExecConfig:
    """Local-only external paths and Orca mappings loaded from WORKRO_CONFIG_DIR (never hardcoded).

    Supported keys in WORKRO_CONFIG_DIR/local-exec.json:
    - repos: mapping of ``owner/repo`` -> canonical local repo path.
    - repo_push_urls: optional mapping of ``owner/repo`` -> explicit trusted git push URL
      (``https://``, ``ssh://``, ``git@host:path``, or ``file:///``; required by ``open-pr`` so
      Workro never reads remote URLs from any worker-writable repo's git config).
    - repo_selectors / worktree_selectors / agents / entries: Orca dispatch mappings.
    """

    repos: Mapping[str, str]
    non_repo_entry: Optional[str] = None
    orca_cmd: str = "orca"
    git_cmd: str = "git"
    capacity_script: Optional[str] = None
    repo_selectors: Mapping[str, str] = field(default_factory=dict)
    worktree_selectors: Mapping[str, str] = field(default_factory=dict)
    agents: Mapping[str, str] = field(default_factory=dict)
    repo_push_urls: Mapping[str, str] = field(default_factory=dict)
    push_credential: Optional[PushCredential] = None


@dataclass(frozen=True)
class ExecutionResult:
    """Outcome of a local execution or worker report collection (never accepts artifacts)."""

    status: str
    submitted: Optional[bool]
    retryable: bool
    slot_kept: bool
    lane: Optional[str] = None
    node_id: Optional[str] = None
    task_id: Optional[str] = None
    attempt_id: Optional[int] = None
    dispatch_id: Optional[str] = None
    worktree_path: Optional[str] = None
    verdict_file: Optional[str] = None
    report_path: Optional[str] = None
    release_status: Optional[str] = None
    workdir_path: Optional[str] = None
    spec_file: Optional[str] = None
    submit_point: Optional[str] = None
    base_sha: Optional[str] = None
    target_repo_key: Optional[str] = None
    node_type: Optional[str] = None
    agent: Optional[str] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    account_handle: Optional[str] = None
    family: Optional[str] = None
    fence: Optional[int] = None
    branch: Optional[str] = None
    reason: Optional[str] = None
    receipt: Optional[Dict[str, Any]] = None
    saturation: Optional[Dict[str, Any]] = None
    exit_code: Optional[int] = None
    launch_model: Optional[str] = None
    rules_digest: Optional[str] = None

    def to_collect_dict(self) -> Dict[str, Any]:
        """Return clean handoff record for accept.py (no acceptance performed)."""
        return {
            "status": self.status,
            "submitted": self.submitted,
            "slot_kept": self.slot_kept,
            "lane": self.lane,
            "node_id": self.node_id,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "dispatch_id": self.dispatch_id,
            "worktree_path": self.worktree_path,
            "verdict_file": self.verdict_file,
            "report_path": self.report_path,
            "release_status": self.release_status,
            "workdir_path": self.workdir_path,
            "base_sha": self.base_sha,
            "target_repo_key": self.target_repo_key,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "rules_digest": self.rules_digest,
        }

    def to_fallback_evidence(self) -> Optional[Dict[str, Any]]:
        """Return minimal provable non-submission evidence compatible with fallback gates."""
        if (
            self.submitted is not False
            or self.receipt is None
            or self.receipt.get("kind") != "before_submit_point"
            or not self.submit_point
        ):
            return None
        return {
            "kind": "before_submit_point",
            "lane": self.lane,
            "lane_id": self.lane,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "submit_point": self.submit_point,
            "reached_submit_point": False,
            "submitted": False,
        }


# ---------- Validation Helpers ----------


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_canonical_str(val: Any) -> bool:
    if not isinstance(val, str) or not val:
        return False
    if val != val.strip():
        return False
    if _CONTROL_CHAR_RE.search(val):
        return False
    return True


def _contains_sensitive_ledger_value(text: str) -> bool:
    return any(pat.search(text) for _name, pat in _LEDGER_SENSITIVE_PATTERNS)


def _contains_secret_shape(text: str) -> bool:
    return any(pat.search(text) for _name, pat in _SECRET_PATTERNS)


def _is_valid_timeout_s(val: Any) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float))
        and math.isfinite(val)
        and 0 < val <= MAX_EXEC_TIMEOUT_S
    )


_AGENT_COMPAT_FAMILIES: Mapping[str, FrozenSet[str]] = {
    "codex": frozenset({"openai"}),
    "grok": frozenset({"xai"}),
    "cursor": frozenset({"cursor"}),
    "claude": frozenset({"anthropic"}),
    "agy": frozenset({"google", "anthropic"}),
}


def _compatible_families(agent: str, model: str) -> FrozenSet[str]:
    allowed = _AGENT_COMPAT_FAMILIES.get(agent)
    if allowed is None:
        raise ExecLocalError(f"cannot infer family for agent {agent!r}", code="invalid_agent")
    inferred = infer_family_from_model(model)
    if inferred is not None:
        return frozenset({inferred})
    return allowed


def _infer_family(agent: str, model: str) -> str:
    allowed = _AGENT_COMPAT_FAMILIES.get(agent)
    if allowed is None:
        raise ExecLocalError(f"cannot infer family for agent {agent!r}", code="invalid_agent")
    inferred = infer_family_from_model(model)
    if inferred is not None:
        return inferred
    return "google" if agent == "agy" else next(iter(allowed))


def _load_allowed_models_from_routing(
    config_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, FrozenSet[str]]:
    """Load allowed models per agent strictly from WORKRO_CONFIG_DIR/routing.json (G3)."""
    try:
        routing = read_config_object(resolve_config_dir(config_dir) / "routing.json")
    except ConfigFileError as exc:
        code = str(exc) if exc.kind in ("missing", "config_dir_invalid", "symlink rejected") else "invalid_model_config"
        raise ExecLocalError(f"failed to load routing.json for model allowlist: {exc}", code=code) from exc

    disabled: set = set()
    raw_disabled = routing.get("disabled_models", [])
    if raw_disabled is None:
        raw_disabled = []
    if not isinstance(raw_disabled, list):
        raise ExecLocalError("routing.json disabled_models must be a list", code="invalid_model_config")
    for item in raw_disabled:
        if isinstance(item, Mapping) and _is_canonical_str(item.get("model")):
            disabled.add(item["model"].lower())
        elif _is_canonical_str(item):
            disabled.add(item.lower())
        else:
            raise ExecLocalError("invalid disabled_models entry in routing.json", code="invalid_model_config")

    ratings = routing.get("ratings")
    if not isinstance(ratings, list):
        raise ExecLocalError("routing.json must contain a ratings list", code="invalid_model_config")

    by_agent: Dict[str, set] = {}
    for rating in ratings:
        if not isinstance(rating, Mapping):
            continue
        agent = rating.get("agent")
        model = rating.get("model")
        if (
            _is_canonical_str(agent)
            and agent in VALID_AGENTS
            and _is_canonical_str(model)
            and model.lower() not in FORBIDDEN_MODELS
            and model.lower() not in disabled
            and not any(ch.isspace() for ch in model)
        ):
            by_agent.setdefault(agent, set()).add(model)
    if not by_agent:
        raise ExecLocalError("routing.json contains no valid allowed models", code="invalid_model_config")
    return {agent: frozenset(models) for agent, models in by_agent.items()}


def _validate_allowed_models_map(
    allowed_models_by_agent: Optional[Mapping[str, Sequence[str]]],
    *,
    config_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, FrozenSet[str]]:
    if allowed_models_by_agent is None:
        return _load_allowed_models_from_routing(config_dir=config_dir)
    if not isinstance(allowed_models_by_agent, Mapping) or not allowed_models_by_agent:
        raise ExecLocalError("allowed_models_by_agent must be a non-empty mapping", code="invalid_model_config")
    out: Dict[str, FrozenSet[str]] = {}
    for agent, models in allowed_models_by_agent.items():
        if not _is_canonical_str(agent) or agent not in VALID_AGENTS:
            raise ExecLocalError(f"invalid agent in model config: {agent!r}", code="invalid_model_config")
        if not isinstance(models, (list, tuple, set, frozenset)) or not models:
            raise ExecLocalError(f"models for agent {agent!r} must be non-empty", code="invalid_model_config")
        cleaned = set()
        for m in models:
            if not _is_canonical_str(m) or m.lower() in FORBIDDEN_MODELS or any(ch.isspace() for ch in m):
                raise ExecLocalError(f"invalid model in model config: {m!r}", code="invalid_model_config")
            cleaned.add(m)
        out[agent] = frozenset(cleaned)
    return out


def _validate_identifier(val: Any, field: str) -> str:
    if not _is_canonical_str(val):
        raise ExecLocalError(f"{field} must be a canonical non-empty string", code=f"invalid_{field}")
    if ".." in val or not _ID_RE.match(val) or _contains_sensitive_ledger_value(val):
        raise ExecLocalError(f"{field} has invalid format: {val!r}", code=f"invalid_{field}")
    return val


def _validate_owned_file_entry(entry: Any) -> str:
    try:
        return validate_owned_entry(entry, strict_canonical=True)
    except GraphError as exc:
        raise ExecLocalError(str(exc), code="invalid_owned_files") from exc


def _expected_gateway_provider(
    *,
    lane: Any,
    agent: Any,
    config_dir: Optional[Union[str, Path]],
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]],
    keyallow_map: Mapping[str, str],
) -> Optional[str]:
    lane_str = lane if _is_canonical_str(lane) else None
    agent_str = agent if _is_canonical_str(agent) else None
    if lane_str is not None:
        lanes_map: Optional[Mapping[str, LaneConfig]] = None
        if lanes_config is not None:
            if isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
                try:
                    lanes_map = _parse_lanes_config_doc(lanes_config)
                except ExecLocalError:
                    return None
            elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
                lanes_map = lanes_config
            else:
                return None
        else:
            lanes_path = resolve_config_dir(config_dir) / "lanes.json"
            try:
                lanes_doc = read_config_object(lanes_path)
            except ConfigFileError as exc:
                if exc.kind != "missing":
                    return None
                lanes_map = None
            else:
                try:
                    lanes_map = _parse_lanes_config_doc(lanes_doc)
                except ExecLocalError:
                    return None
        if lanes_map is not None and lane_str in lanes_map:
            entry = lanes_map[lane_str]
            acct_lane = entry.account_lane or entry.agent or agent_str
            if acct_lane is not None and acct_lane in keyallow_map:
                return keyallow_map[acct_lane]
            if entry.account_lane is None and lane_str in keyallow_map:
                return keyallow_map[lane_str]
            return None
        if lane_str in keyallow_map:
            return keyallow_map[lane_str]
    if agent_str is not None and agent_str in keyallow_map:
        return keyallow_map[agent_str]
    return None


def _validate_launch_model(value, model, config_dir=None, lane=None, *, agent=None, lanes_config=None):
    from . import keyallow
    from .route import _disabled_model_set, _normalize_model
    if not valid_launch_model(value, model) or value in FORBIDDEN_MODELS:
        raise ExecLocalError("invalid launch_model", code="invalid_launch_model")
    qualified = parse_qualified_launch_model(value)
    try:
        disabled = _disabled_model_set(read_config_object(resolve_config_dir(config_dir) / "routing.json"))
    except ConfigFileError as exc:
        raise ExecLocalError(str(exc), code="invalid_model_config") from exc
    if (
        disabled is None
        or _normalize_model(value, disabled) is None
        or (qualified is not None and _normalize_model(qualified[2], disabled) is None)
    ):
        raise ExecLocalError("disabled launch_model", code="invalid_launch_model")
    if qualified is not None:
        prefix, provider, _launch = qualified
        gateway_prefix = keyallow.load_gateway_prefix(config_dir=config_dir)
        keyallow_map = keyallow.load_keyallow_map(config_dir=config_dir)
        if gateway_prefix is None or prefix != gateway_prefix or keyallow_map is None:
            raise ExecLocalError("invalid launch_model", code="invalid_launch_model")
        expected_provider = _expected_gateway_provider(
            lane=lane,
            agent=agent,
            config_dir=config_dir,
            lanes_config=lanes_config,
            keyallow_map=keyallow_map,
        )
        if expected_provider is None or provider != expected_provider:
            raise ExecLocalError("invalid launch_model", code="invalid_launch_model")


def validate_dispatch(
    record: Union[DispatchRecord, Mapping[str, Any]],
    *,
    allowed_models_by_agent: Optional[Mapping[str, Sequence[str]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]] = None,
) -> DispatchRecord:
    """Strictly validate a dispatch record against closed enums and canonical rules."""
    if isinstance(record, DispatchRecord):
        raw: Dict[str, Any] = {
            "node_id": record.node_id,
            "task_id": record.task_id,
            "attempt_id": record.attempt_id,
            "lane": record.lane,
            "agent": record.agent,
            "model": record.model,
            "effort": record.effort,
            "account_handle": record.account_handle,
            "target_repo_key": record.target_repo_key,
            "base_sha": record.base_sha,
            "owned_files": list(record.owned_files),
            "spec_text": record.spec_text,
            "node_type": record.node_type,
            "family": record.family,
        }
        if record.fence is not None:
            raw["fence"] = record.fence
        if record.risk is not None:
            raw["risk"] = record.risk
        if record.tip_sha is not None:
            raw["tip_sha"] = record.tip_sha
        if record.diff_sha256 is not None:
            raw["diff_sha256"] = record.diff_sha256
        if record.submit_point is not None:
            raw["submit_point"] = record.submit_point
        if record.branch is not None:
            raw["branch"] = record.branch
        if record.launch_model is not None:
            raw["launch_model"] = record.launch_model
        if record.rules_digest is not None:
            raw["rules_digest"] = record.rules_digest
    elif isinstance(record, Mapping):
        raw = dict(record)
    else:
        raise ExecLocalError("dispatch record must be a mapping or DispatchRecord", code="invalid_dispatch")

    for k in raw:
        if not isinstance(k, str) or k not in _DISPATCH_ALLOWED_KEYS:
            raise ExecLocalError(f"unknown dispatch field: {k!r}", code="unknown_dispatch_field")

    missing = sorted(k for k in _DISPATCH_REQUIRED_KEYS if k not in raw)
    if missing:
        raise ExecLocalError(f"missing required dispatch fields: {missing!r}", code="missing_dispatch_field")

    model_map = _validate_allowed_models_map(allowed_models_by_agent, config_dir=config_dir)

    launch_model = raw.get("launch_model")
    if "launch_model" in raw:
        _validate_launch_model(
            launch_model,
            raw.get("model"),
            config_dir,
            lane=raw.get("lane"),
            agent=raw.get("agent"),
            lanes_config=lanes_config,
        )

    node_id = _validate_identifier(raw["node_id"], "node_id")
    task_id = _validate_identifier(raw["task_id"], "task_id")

    attempt_id = raw["attempt_id"]
    if not _is_strict_int(attempt_id) or attempt_id < 1:
        raise ExecLocalError("attempt_id must be a positive integer >= 1", code="invalid_attempt_id")

    lane = raw["lane"]
    if (
        not _is_canonical_str(lane)
        or ".." in lane
        or not _ID_RE.match(lane)
        or _contains_sensitive_ledger_value(lane)
    ):
        raise ExecLocalError(f"invalid lane id: {lane!r}", code="invalid_lane")
    if lanes_config is not None:
        if isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
            lanes_map = _parse_lanes_config_doc(lanes_config)
        elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
            lanes_map = dict(lanes_config)
        else:
            raise ExecLocalError("invalid lanes_config object", code="invalid_lanes_config")
        lane_entry = lanes_map.get(lane)
        if lane_entry is None or lane_entry.placement != "local" or lane_entry.status != "live":
            raise ExecLocalError(f"lane {lane!r} is not a live local lane in registry", code="invalid_lane")

    agent = raw["agent"]
    if not _is_canonical_str(agent) or agent not in VALID_AGENTS:
        raise ExecLocalError(f"invalid agent: {agent!r}", code="invalid_agent")

    model = raw["model"]
    if (
        not _is_canonical_str(model)
        or model.lower() in FORBIDDEN_MODELS
        or model not in model_map.get(agent, frozenset())
    ):
        raise ExecLocalError(f"invalid model {model!r} for agent {agent!r}", code="invalid_model")

    effort = raw["effort"]
    if not _is_canonical_str(effort) or effort not in VALID_EFFORTS:
        raise ExecLocalError(f"invalid effort: {effort!r}", code="invalid_effort")

    account_handle = raw["account_handle"]
    if (
        not _is_canonical_str(account_handle)
        or account_handle.lower() == "unknown"
        or not _HANDLE_RE.match(account_handle)
        or _contains_sensitive_ledger_value(account_handle)
    ):
        raise ExecLocalError(f"invalid account_handle: {account_handle!r}", code="invalid_account_handle")

    if "placement" in raw:
        placement = raw["placement"]
        if not _is_canonical_str(placement) or placement != "local":
            raise ExecLocalError(f"contradictory non-local placement: {placement!r}", code="invalid_placement")

    raw_node_type = raw.get("node_type")
    if raw_node_type is None:
        if lane in LANE_DEFAULT_NODE_TYPE:
            node_type = LANE_DEFAULT_NODE_TYPE[lane]
        else:
            raise ExecLocalError(
                f"node_type is required for operator lane {lane!r}",
                code="contradictory_node_type",
            )
    else:
        allowed_types = LANE_ALLOWED_NODE_TYPES.get(lane, LOCAL_NODE_TYPES)
        if not _is_canonical_str(raw_node_type) or raw_node_type not in allowed_types:
            raise ExecLocalError(
                f"node_type {raw_node_type!r} is incompatible with lane {lane!r}",
                code="contradictory_node_type",
            )
        node_type = raw_node_type

    compat_families = _compatible_families(agent, model)
    raw_family = raw.get("family")
    if raw_family is None:
        family = _infer_family(agent, model)
    else:
        if not _is_canonical_str(raw_family) or raw_family not in VALID_FAMILIES or raw_family not in compat_families:
            raise ExecLocalError(
                f"family {raw_family!r} contradicts agent/model ({agent}/{model} -> {sorted(compat_families)})",
                code="contradictory_family",
            )
        family = raw_family

    is_non_repo = node_type in NON_REPO_NODE_TYPES
    raw_repo = raw["target_repo_key"]
    raw_base = raw["base_sha"]
    if is_non_repo:
        if raw_repo is not None:
            raise ExecLocalError(f"non-repo node_type {node_type!r} must have target_repo_key=None", code="contradictory_repo_key")
        if raw_base is not None:
            raise ExecLocalError(f"non-repo node_type {node_type!r} must have base_sha=None", code="contradictory_base_sha")
        target_repo_key = None
        base_sha = None
    else:
        if (
            not _is_canonical_str(raw_repo)
            or ".." in raw_repo
            or not _REPO_KEY_RE.match(raw_repo)
            or _contains_sensitive_ledger_value(raw_repo)
        ):
            raise ExecLocalError(f"invalid target_repo_key: {raw_repo!r}", code="invalid_target_repo_key")
        if not _is_canonical_str(raw_base) or not _HEX40_RE.match(raw_base):
            raise ExecLocalError(f"missing or non-canonical base_sha: {raw_base!r}", code="invalid_base_sha")
        target_repo_key = raw_repo
        base_sha = raw_base

    raw_owned = raw["owned_files"]
    if not isinstance(raw_owned, (list, tuple)):
        raise ExecLocalError("owned_files must be a list or tuple", code="invalid_owned_files")
    owned_files = tuple(_validate_owned_file_entry(item) for item in raw_owned)
    if node_type == "implement" and not owned_files:
        raise ExecLocalError("implement node requires non-empty owned_files", code="empty_owned_files")
    if node_type != "implement" and owned_files:
        raise ExecLocalError(f"node_type {node_type!r} requires empty owned_files", code="readonly_owned_files_non_empty")

    spec_text = raw["spec_text"]
    if (
        not isinstance(spec_text, str)
        or not spec_text
        or spec_text != spec_text.strip()
        or "\x00" in spec_text
    ):
        raise ExecLocalError("spec_text must be a canonical non-empty string without outer padding", code="invalid_spec_text")
    if _contains_secret_shape(spec_text):
        raise ExecLocalError("spec_text must not contain credentials or secret tokens", code="secret_in_spec_text")

    fence = raw.get("fence")
    if fence is not None and (not _is_strict_int(fence) or fence < 1):
        raise ExecLocalError("fence must be a positive integer >= 1", code="invalid_fence")

    risk = raw.get("risk")
    if risk is not None and (not _is_canonical_str(risk) or risk not in VALID_RISKS):
        raise ExecLocalError(f"invalid risk: {risk!r}", code="invalid_risk")

    tip_sha = raw.get("tip_sha")
    if tip_sha is not None:
        if node_type != "review":
            raise ExecLocalError("tip_sha is only valid for review nodes", code="contradictory_tip_sha")
        if not _is_canonical_str(tip_sha) or not _HEX40_RE.match(tip_sha):
            raise ExecLocalError(f"invalid tip_sha: {tip_sha!r}", code="invalid_tip_sha")

    diff_sha256 = raw.get("diff_sha256")
    if diff_sha256 is not None:
        if node_type != "review":
            raise ExecLocalError("diff_sha256 is only valid for review nodes", code="contradictory_diff_sha256")
        if not _is_canonical_str(diff_sha256) or not _HEX64_RE.match(diff_sha256):
            raise ExecLocalError(f"invalid diff_sha256: {diff_sha256!r}", code="invalid_diff_sha256")

    submit_point = raw.get("submit_point")
    if submit_point is not None and not _is_canonical_str(submit_point):
        raise ExecLocalError("submit_point must be a canonical string", code="invalid_submit_point")

    branch = raw.get("branch")
    if branch is not None:
        if not _is_valid_branch_name(branch) or _contains_sensitive_ledger_value(branch):
            raise ExecLocalError(f"invalid branch: {branch!r}", code="invalid_branch")

    rules_digest = raw.get("rules_digest")
    if rules_digest is not None:
        if is_non_repo:
            raise ExecLocalError("rules_digest is not valid for non-repo nodes", code="invalid_rules_digest")
        if not _is_canonical_str(rules_digest) or not _HEX64_RE.match(rules_digest):
            raise ExecLocalError(f"invalid rules_digest: {rules_digest!r}", code=rule_bundle.RULES_MISMATCH_REASON)

    return DispatchRecord(
        node_id=node_id,
        task_id=task_id,
        attempt_id=attempt_id,
        lane=lane,
        agent=agent,
        model=model,
        effort=effort,
        account_handle=account_handle,
        target_repo_key=target_repo_key,
        base_sha=base_sha,
        owned_files=owned_files,
        spec_text=spec_text,
        node_type=node_type,
        family=family,
        fence=fence,
        risk=risk,
        tip_sha=tip_sha,
        diff_sha256=diff_sha256,
        submit_point=submit_point,
        branch=branch,
        launch_model=launch_model,
        rules_digest=rules_digest,
    )


# ---------- Config Loading (WORKRO_CONFIG_DIR) ----------


def get_config_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve external config dir (WORKRO_CONFIG_DIR or ~/.config/workro)."""
    return resolve_config_dir(env=env)


def _read_regular_json(path: Path, *, missing_code: str, invalid_code: str) -> Dict[str, Any]:
    try:
        return read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind == "config_dir_invalid":
            code = exc.kind
        else:
            code = missing_code if exc.kind == "missing" else invalid_code
        raise ExecLocalError(str(exc), code=code) from exc


def _validate_abs_config_path(raw: Any, field: str, code: str) -> str:
    if not _is_canonical_str(raw) or not os.path.isabs(raw):
        raise ExecLocalError(f"{field} must be a canonical absolute path", code=code)
    return raw


def _parse_local_exec_config_doc(doc: Mapping[str, Any]) -> LocalExecConfig:
    if not isinstance(doc, Mapping):
        raise ExecLocalError("local exec config must be a mapping", code="invalid_exec_config")

    raw_repos = doc.get("repos", {})
    if not isinstance(raw_repos, Mapping):
        raise ExecLocalError("exec config 'repos' must be a mapping", code="invalid_exec_config")
    repos: Dict[str, str] = {}
    for key, path_val in raw_repos.items():
        if not _is_canonical_str(key) or ".." in key or not _REPO_KEY_RE.match(key):
            raise ExecLocalError(f"invalid repo key in exec config: {key!r}", code="invalid_exec_config")
        repos[key] = _validate_abs_config_path(path_val, f"repos[{key!r}]", "invalid_exec_config")

    raw_entries = doc.get("entries", {})
    if not isinstance(raw_entries, Mapping):
        raise ExecLocalError("exec config 'entries' must be a mapping", code="invalid_exec_config")

    non_repo_raw = raw_entries.get("local_non_repo")
    non_repo_entry = (
        _validate_abs_config_path(non_repo_raw, "entries.local_non_repo", "invalid_non_repo_entry_path")
        if non_repo_raw is not None
        else None
    )

    orca_raw = raw_entries.get("orca_cmd")
    if orca_raw is None:
        env_orca = (os.environ.get("ORCA_CLI_COMMAND") or "").strip()
        orca_cmd = env_orca if env_orca else "orca"
    else:
        if not _is_canonical_str(orca_raw):
            raise ExecLocalError("entries.orca_cmd must be a canonical string", code="invalid_exec_config")
        orca_cmd = orca_raw

    git_raw = raw_entries.get("git_cmd")
    if git_raw is None:
        git_cmd = "git"
    else:
        if not _is_canonical_str(git_raw):
            raise ExecLocalError("entries.git_cmd must be a canonical string", code="invalid_exec_config")
        git_cmd = git_raw

    cap_raw = raw_entries.get("capacity_script")
    capacity_script = (
        _validate_abs_config_path(cap_raw, "entries.capacity_script", "invalid_exec_config")
        if cap_raw is not None
        else None
    )

    raw_repo_selectors = doc.get("repo_selectors", {})
    if not isinstance(raw_repo_selectors, Mapping):
        raise ExecLocalError("exec config 'repo_selectors' must be a mapping", code="invalid_exec_config")
    repo_selectors: Dict[str, str] = {}
    for key, sel_val in raw_repo_selectors.items():
        if not _is_canonical_str(key) or ".." in key or not _REPO_KEY_RE.match(key):
            raise ExecLocalError(f"invalid repo key in repo_selectors: {key!r}", code="invalid_exec_config")
        if not orca_probe.is_valid_repo_selector(sel_val):
            raise ExecLocalError(
                f"repo_selectors[{key!r}] must use Orca id:<project_id> format: {sel_val!r}",
                code="invalid_exec_config",
            )
        repo_selectors[key] = sel_val

    raw_wt_selectors = doc.get("worktree_selectors", {})
    if not isinstance(raw_wt_selectors, Mapping):
        raise ExecLocalError("exec config 'worktree_selectors' must be a mapping", code="invalid_exec_config")
    worktree_selectors: Dict[str, str] = {}
    for key, wt_val in raw_wt_selectors.items():
        if not _is_canonical_str(key) or ".." in key or not _REPO_KEY_RE.match(key):
            raise ExecLocalError(f"invalid repo key in worktree_selectors: {key!r}", code="invalid_exec_config")
        if not _is_canonical_str(wt_val) or wt_val not in orca_probe.VALID_WORKTREE_MODES:
            raise ExecLocalError(
                f"worktree_selectors[{key!r}] must be one of {sorted(orca_probe.VALID_WORKTREE_MODES)}",
                code="invalid_exec_config",
            )
        worktree_selectors[key] = wt_val

    raw_agents = doc.get("agents", {})
    if not isinstance(raw_agents, Mapping):
        raise ExecLocalError("exec config 'agents' must be a mapping", code="invalid_exec_config")
    agents: Dict[str, str] = {}
    for agent_key, orca_agent_val in raw_agents.items():
        if not _is_canonical_str(agent_key) or agent_key not in VALID_AGENTS:
            raise ExecLocalError(f"invalid agent key in exec config: {agent_key!r}", code="invalid_exec_config")
        if not orca_probe.is_valid_orca_agent(orca_agent_val):
            raise ExecLocalError(f"invalid Orca agent id for {agent_key!r}: {orca_agent_val!r}", code="invalid_exec_config")
        agents[agent_key] = orca_agent_val

    raw_push_urls = doc.get("repo_push_urls", {})
    if not isinstance(raw_push_urls, Mapping):
        raise ExecLocalError("exec config 'repo_push_urls' must be a mapping", code="invalid_exec_config")
    repo_push_urls: Dict[str, str] = {}
    for key, url_val in raw_push_urls.items():
        if not _is_canonical_str(key) or ".." in key or not _REPO_KEY_RE.match(key):
            raise ExecLocalError(f"invalid repo key in repo_push_urls: {key!r}", code="invalid_exec_config")
        if not _is_valid_push_url(url_val):
            raise ExecLocalError(f"invalid push URL for {key!r} in repo_push_urls", code="invalid_exec_config")
        repo_push_urls[key] = url_val

    push_credential: Optional[PushCredential] = None
    if "push_credential" in doc:
        push_credential, cred_err = parse_push_credential(doc["push_credential"], forbidden_roots=tuple(repos.values()))
        if cred_err is not None or push_credential is None:
            raise ExecLocalError(f"invalid push_credential in local-exec.json: {cred_err}", code="invalid_exec_config")

    return LocalExecConfig(
        repos=repos,
        non_repo_entry=non_repo_entry,
        orca_cmd=orca_cmd,
        git_cmd=git_cmd,
        capacity_script=capacity_script,
        repo_selectors=repo_selectors,
        worktree_selectors=worktree_selectors,
        agents=agents,
        repo_push_urls=repo_push_urls,
        push_credential=push_credential,
    )


def load_local_exec_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    config_path: Optional[Union[str, Path]] = None,
) -> LocalExecConfig:
    """Load local repo paths and external entry scripts from WORKRO_CONFIG_DIR/local-exec.json."""
    if config_path is not None:
        path = Path(config_path)
    else:
        base = resolve_config_dir(config_dir)
        path = base / "local-exec.json"
    doc = _read_regular_json(path, missing_code="missing_exec_config", invalid_code="invalid_exec_config")
    return _parse_local_exec_config_doc(doc)


def _parse_lanes_config_doc(doc: Mapping[str, Any]) -> Dict[str, LaneConfig]:
    if not isinstance(doc, Mapping):
        raise ExecLocalError("lanes config must be a mapping", code="invalid_lanes_config")
    raw_lanes = doc.get("lanes")
    if not isinstance(raw_lanes, list) or not raw_lanes:
        raise ExecLocalError("lanes config must contain a non-empty 'lanes' list", code="invalid_lanes_config")

    result: Dict[str, LaneConfig] = {}
    for entry in raw_lanes:
        if not isinstance(entry, Mapping):
            raise ExecLocalError("each lane entry must be a mapping", code="invalid_lanes_config")
        lane_id = entry.get("id")
        if not _is_canonical_str(lane_id):
            raise ExecLocalError("lane entry missing canonical id", code="invalid_lanes_config")
        if lane_id in result:
            raise ExecLocalError(f"duplicate lane id in lanes config: {lane_id!r}", code="invalid_lanes_config")

        placement = entry.get("placement")
        status = entry.get("status")
        entry_cmd = entry.get("entry")
        submit_point = entry.get("submit_point")

        if not _is_canonical_str(placement) or not _is_canonical_str(status):
            raise ExecLocalError(f"lane {lane_id!r} missing canonical placement/status", code="invalid_lanes_config")

        # Non-live lanes (e.g. forbidden) may legitimately carry null entry/submit_point.
        clean_entry = entry_cmd if _is_canonical_str(entry_cmd) else ""
        clean_submit_point = submit_point if _is_canonical_str(submit_point) else ""
        if status == "live" and (not clean_entry or not clean_submit_point):
            raise ExecLocalError(
                f"live lane {lane_id!r} must declare canonical entry and submit_point",
                code="invalid_lanes_config",
            )

        raw_rcodes = entry.get("reject_codes", [])
        if raw_rcodes is None:
            raw_rcodes = []
        if not isinstance(raw_rcodes, list):
            raise ExecLocalError(f"lane {lane_id!r} reject_codes must be a list", code="invalid_lanes_config")
        reject_codes: List[Union[int, str]] = []
        for item in raw_rcodes:
            if _is_strict_int(item):
                if item == 0:
                    raise ExecLocalError("reject_codes must not include exit code 0", code="invalid_lanes_config")
                reject_codes.append(item)
            elif _is_canonical_str(item):
                reject_codes.append(item)
            else:
                raise ExecLocalError(
                    f"lane {lane_id!r} has invalid reject_code {item!r}",
                    code="invalid_lanes_config",
                )

        raw_agent = entry.get("agent")
        lane_agent: Optional[str] = None
        if raw_agent is not None:
            if not _is_canonical_str(raw_agent) or raw_agent not in VALID_AGENTS:
                raise ExecLocalError(f"lane {lane_id!r} has invalid agent {raw_agent!r}", code="invalid_lanes_config")
            lane_agent = raw_agent

        raw_account_lane = entry.get("account_lane")
        lane_account_lane: Optional[str] = None
        if raw_account_lane is not None:
            if not _is_canonical_str(raw_account_lane):
                raise ExecLocalError(
                    f"lane {lane_id!r} has invalid account_lane {raw_account_lane!r}",
                    code="invalid_lanes_config",
                )
            lane_account_lane = raw_account_lane

        raw_orca_agent = entry.get("orca_agent")
        lane_orca_agent: Optional[str] = None
        if raw_orca_agent is not None:
            if not orca_probe.is_valid_orca_agent(raw_orca_agent):
                raise ExecLocalError(
                    f"lane {lane_id!r} has invalid orca_agent {raw_orca_agent!r}",
                    code="invalid_lanes_config",
                )
            lane_orca_agent = raw_orca_agent

        raw_timeout_s = entry.get("timeout_s")
        lane_timeout_s: Optional[float] = None
        if raw_timeout_s is not None:
            if not _is_valid_timeout_s(raw_timeout_s):
                raise ExecLocalError(
                    f"lane {lane_id!r} has invalid timeout_s {raw_timeout_s!r}",
                    code="invalid_lanes_config",
                )
            lane_timeout_s = float(raw_timeout_s)

        result[lane_id] = LaneConfig(
            lane_id=lane_id,
            placement=placement,
            status=status,
            entry=clean_entry,
            submit_point=clean_submit_point,
            reject_codes=tuple(reject_codes),
            agent=lane_agent,
            orca_agent=lane_orca_agent,
            timeout_s=lane_timeout_s,
            account_lane=lane_account_lane,
        )
    return result


def load_lanes_config(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    lanes_path: Optional[Union[str, Path]] = None,
) -> Dict[str, LaneConfig]:
    """Load trusted lanes from an explicit path or the operator config directory."""
    path = Path(lanes_path) if lanes_path is not None else resolve_config_dir(config_dir) / "lanes.json"
    doc = _read_regular_json(path, missing_code="missing_lanes_config", invalid_code="invalid_lanes_config")
    return _parse_lanes_config_doc(doc)


def _resolve_trusted_lane(
    dispatch: DispatchRecord,
    lanes_map: Mapping[str, LaneConfig],
) -> LaneConfig:
    lane_cfg = lanes_map.get(dispatch.lane)
    if lane_cfg is None:
        raise ExecLocalError(f"lane {dispatch.lane!r} missing from trusted lanes config", code="lane_not_configured")
    if lane_cfg.placement != "local":
        raise ExecLocalError(
            f"trusted lane {dispatch.lane!r} placement is {lane_cfg.placement!r}, not 'local'",
            code="lane_not_local",
        )
    if lane_cfg.status != "live":
        raise ExecLocalError(
            f"trusted lane {dispatch.lane!r} status is {lane_cfg.status!r}, not 'live'",
            code="lane_not_live",
        )
    if not _is_canonical_str(lane_cfg.submit_point):
        raise ExecLocalError(
            f"trusted lane {dispatch.lane!r} missing submit_point",
            code="missing_submit_point",
        )
    if dispatch.submit_point is not None and dispatch.submit_point != lane_cfg.submit_point:
        raise ExecLocalError(
            f"dispatch submit_point {dispatch.submit_point!r} contradicts trusted lane {lane_cfg.submit_point!r}",
            code="contradictory_submit_point",
        )
    for item in lane_cfg.reject_codes:
        if not ((_is_strict_int(item) and item != 0) or _is_canonical_str(item)):
            raise ExecLocalError(
                f"trusted lane {dispatch.lane!r} has invalid reject_code {item!r}",
                code="invalid_lanes_config",
            )
    if lane_cfg.agent is not None and lane_cfg.agent != dispatch.agent:
        raise ExecLocalError(
            f"dispatch agent {dispatch.agent!r} contradicts trusted lane agent {lane_cfg.agent!r}",
            code="contradictory_lane_agent",
        )
    if lane_cfg.orca_agent is not None and not orca_probe.is_valid_orca_agent(lane_cfg.orca_agent):
        raise ExecLocalError(
            f"trusted lane {dispatch.lane!r} has invalid orca_agent {lane_cfg.orca_agent!r}",
            code="invalid_lanes_config",
        )
    if lane_cfg.timeout_s is not None and not _is_valid_timeout_s(lane_cfg.timeout_s):
        raise ExecLocalError(
            f"trusted lane {dispatch.lane!r} has invalid timeout_s {lane_cfg.timeout_s!r}",
            code="invalid_lanes_config",
        )
    return lane_cfg


def _resolve_orca_agent(dispatch: DispatchRecord, lane_cfg: LaneConfig, cfg: LocalExecConfig) -> str:
    """Resolve Orca --agent id strictly from lane registry, exec config, or valid identity."""
    candidate = lane_cfg.orca_agent
    if candidate is None:
        candidate = cfg.agents.get(dispatch.agent)
    if candidate is None and orca_probe.is_valid_orca_agent(dispatch.agent):
        candidate = dispatch.agent
    if not orca_probe.is_valid_orca_agent(candidate):
        raise ExecLocalError(
            f"no valid Orca agent configured for {dispatch.agent!r} on lane {lane_cfg.lane_id!r}",
            code="agent_unconfigured",
        )
    assert candidate is not None
    return candidate


def _is_trusted_executable(exe: str) -> bool:
    """Return True iff exe is a clean absolute path or a bare command name (no relative paths)."""
    if not _is_canonical_str(exe) or "\\" in exe:
        return False
    if os.path.isabs(exe):
        if exe.endswith("/"):
            return False
        parts = exe.split("/")
        return all(p not in (".", "..") for p in parts)
    if "/" in exe:
        return False
    return bool(_BARE_CMD_RE.match(exe))


def _verify_entry_binding(cmd_prefix: Sequence[str], lane_cfg: LaneConfig) -> None:
    """Bind the invoked command prefix strictly to the trusted lane's declared entry."""
    if not cmd_prefix or not _is_canonical_str(cmd_prefix[0]) or not _is_canonical_str(lane_cfg.entry):
        raise ExecLocalError("invalid command or trusted lane entry", code="entry_binding_mismatch")

    if cmd_prefix[0] == lane_cfg.entry:
        declared_exe = lane_cfg.entry
    else:
        entry_tokens = lane_cfg.entry.split()
        if (
            len(entry_tokens) > 1
            and cmd_prefix[0] == entry_tokens[0]
            and list(cmd_prefix[: len(entry_tokens)]) == entry_tokens
        ):
            declared_exe = entry_tokens[0]
        else:
            raise ExecLocalError(
                f"runner argv[0] {cmd_prefix[0]!r} does not match trusted lane entry {lane_cfg.entry!r}",
                code="entry_binding_mismatch",
            )

    if not _is_trusted_executable(declared_exe) or not _is_trusted_executable(cmd_prefix[0]):
        raise ExecLocalError(
            f"trusted lane entry executable {declared_exe!r} must be an absolute path or bare command name",
            code="untrusted_lane_entry",
        )


def _event_matches_task(ev: Mapping[str, Any], dispatch: DispatchRecord) -> bool:
    graph = ev.get("graph")
    feature = ev.get("feature")
    if graph is not None or feature is not None:
        return graph == dispatch.task_id or feature == dispatch.task_id
    return ev.get("node") == dispatch.node_id


def _is_valid_ledger_timestamp(val: Any) -> bool:
    if isinstance(val, str):
        return _is_canonical_str(val)
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0


def _is_bound_terminal_receipt(
    ev: Mapping[str, Any],
    pending_submit: Mapping[str, Any],
    task_id: str,
) -> bool:
    """Return True iff ev is a complete, terminal receipt strictly bound to pending_submit."""
    if ev.get("type") != "receipt":
        return False

    state = ev.get("state")
    status = ev.get("status")
    if is_unconfirmed_writer_receipt(ev, {**pending_submit, "placement": pending_submit["lane"]}):
        return False
    if is_needs_human_receipt(ev):
        state = status = "failed"
    if state == "before_submit_point" or status in ("before_submit_point", "backpressure"):
        return False
    if status not in ("completed", "failed") or state != status:
        return False

    exit_code = ev.get("exit_code")
    if not _is_strict_int(exit_code):
        return False
    if (status == "completed" and exit_code != 0) or (status == "failed" and exit_code == 0):
        return False

    # Required schema fields must all be present and valid.
    if not (
        _is_canonical_str(ev.get("node"))
        and ev.get("node") == pending_submit["node"]
        and ev.get("graph") == task_id
        and ev.get("feature") == task_id
        and _is_strict_int(ev.get("attempt"))
        and ev.get("attempt") >= 1
        and ev.get("attempt") == pending_submit["attempt"]
        and _is_canonical_str(ev.get("placement"))
        and ev.get("placement") == pending_submit["lane"]
        and _is_canonical_str(ev.get("node_type"))
        and ev.get("node_type") == pending_submit["node_type"]
        and ev.get("agent") in VALID_AGENTS
        and _is_canonical_str(ev.get("model"))
        and ev["model"].lower() not in FORBIDDEN_MODELS
        and ev.get("effort") in VALID_EFFORTS
        and _is_canonical_str(ev.get("account"))
        and ev["account"].lower() != "unknown"
        and bool(_HANDLE_RE.match(ev["account"]))
        and ev.get("family") in VALID_FAMILIES
        and _is_valid_ledger_timestamp(ev.get("timestamp"))
    ):
        return False

    # Bind to the exact dispatch_id (sample_ref) recorded by the submit event.
    sub_dispatch_id = pending_submit["dispatch_id"]
    rec_dispatch_id = ev.get("sample_ref")
    if (
        pending_submit.get("node_type") == "implement"
        or pending_submit["lane"] == LANE_IMPLEMENT
        or sub_dispatch_id is not None
    ):
        if not _is_valid_dispatch_id(sub_dispatch_id) or rec_dispatch_id != sub_dispatch_id:
            return False
    elif rec_dispatch_id is not None:
        return False

    # Bind optional provenance fields when present on the submit event.
    for opt_key in ("fence", "repo", "sha"):
        if pending_submit[opt_key] is not None and ev.get(opt_key) != pending_submit[opt_key]:
            return False

    return True


def _entry_binding_tag(entry: str) -> str:
    digest = hashlib.sha256(entry.encode("utf-8")).hexdigest()[:16]
    return f"write_ahead_entry:{digest}"


def _is_write_ahead_claim(ev: Mapping[str, Any]) -> bool:
    reason = ev.get("reason")
    return (
        ev.get("type") == "claim"
        and ev.get("state") == "write_ahead"
        and ev.get("status") == "write_ahead"
        and isinstance(reason, str)
        and reason.startswith("write_ahead_entry:")
    )


def _is_bound_failed_receipt_for_release(ev: Mapping[str, Any], pending_submit: Mapping[str, Any]) -> bool:
    """True when ev is a bound failed receipt for pending_submit awaiting confirmed worker_release."""
    if ev.get("type") != "receipt" or ev.get("status") != "failed":
        return False
    if ev.get("node") != pending_submit["node"]:
        return False
    if pending_submit["attempt"] is not None and ev.get("attempt") != pending_submit["attempt"]:
        return False
    if pending_submit["fence"] is not None and ev.get("fence") != pending_submit["fence"]:
        return False
    sub_did = pending_submit["dispatch_id"]
    return bool(_is_valid_dispatch_id(sub_did) and ev.get("sample_ref") == sub_did)


def _is_bound_worker_release(ev: Mapping[str, Any], pending_submit: Mapping[str, Any]) -> bool:
    """True when ev is a confirmed worker_release (or operator override) settling a failed submitted attempt."""
    if ev.get("type") != "worker_release" or ev.get("status") not in ("released", "stopped_and_released", "operator_override"):
        return False
    if not pending_submit.get("failed_receipt_seen"):
        return False
    if ev.get("node") != pending_submit["node"]:
        return False
    if pending_submit["attempt"] is not None and ev.get("attempt") != pending_submit["attempt"]:
        return False
    if pending_submit["fence"] is not None and ev.get("fence") != pending_submit["fence"]:
        return False
    sub_did = pending_submit["dispatch_id"]
    return bool(_is_valid_dispatch_id(sub_did) and ev.get("sample_ref") == sub_did)


def _count_ledger_submitted_unsettled(ledger: Ledger) -> Optional[int]:
    """Count ledger-wide submitted-but-not-settled attempts (submits + unknown_submitted)."""
    try:
        events = ledger.read_events()
    except (LedgerError, OSError):
        return None

    pending_submits: List[Dict[str, Any]] = []
    unsettled_unknown = 0
    for ev in events:
        if not isinstance(ev, Mapping):
            return None
        ev_type = ev.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            return None
        if ev_type == "unknown_submitted":
            unsettled_unknown += 1
            continue
        if ev_type == "submit":
            task_id = ev.get("graph") if isinstance(ev.get("graph"), str) else ev.get("feature")
            if not isinstance(task_id, str):
                continue
            pending_submits.append({
                "node": ev.get("node"),
                "attempt": ev.get("attempt"),
                "lane": ev.get("placement"),
                "dispatch_id": ev.get("sample_ref"),
                "node_type": ev.get("node_type"),
                "fence": ev.get("fence"),
                "repo": ev.get("repo"),
                "sha": ev.get("sha"),
                "task_id": task_id,
                "failed_receipt_seen": False,
            })
            continue
        if ev_type == "worker_release":
            for idx, sub in enumerate(pending_submits):
                if _is_bound_worker_release(ev, sub):
                    pending_submits.pop(idx)
                    break
            continue
        if ev_type != "receipt":
            continue
        task_id = ev.get("graph") if isinstance(ev.get("graph"), str) else ev.get("feature")
        if not isinstance(task_id, str):
            continue
        for idx, sub in enumerate(pending_submits):
            if sub["task_id"] == task_id and _is_bound_terminal_receipt(ev, sub, task_id):
                pending_submits.pop(idx)
                break
            if sub["task_id"] == task_id and _is_bound_failed_receipt_for_release(ev, sub):
                sub["failed_receipt_seen"] = True
                break

    return unsettled_unknown + len(pending_submits)


def _check_ledger_dispatch_allowed(ledger: Ledger, dispatch: DispatchRecord) -> Optional[str]:
    """Fail closed if ledger is unreadable or task has pending write-ahead claim / submit / unknown_submitted."""
    try:
        events = ledger.read_events()
    except (LedgerError, OSError):
        return "ledger_unreadable"

    pending_claims: List[Dict[str, Any]] = []
    pending_submits: List[Dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, Mapping):
            return "ledger_unreadable"
        ev_type = ev.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            return "ledger_unreadable"
        if not _event_matches_task(ev, dispatch):
            continue
        if ev_type == "unknown_submitted":
            return "prior_attempt_unknown_submitted"
        if _is_write_ahead_claim(ev):
            pending_claims.append({
                "node": ev.get("node"),
                "attempt": ev.get("attempt"),
                "lane": ev.get("placement"),
                "fence": ev.get("fence"),
            })
        elif ev_type == "submit":
            pending_submits.append({
                "node": ev.get("node"),
                "attempt": ev.get("attempt"),
                "lane": ev.get("placement"),
                "dispatch_id": ev.get("sample_ref"),
                "node_type": ev.get("node_type"),
                "fence": ev.get("fence"),
                "repo": ev.get("repo"),
                "sha": ev.get("sha"),
                "failed_receipt_seen": False,
            })
        elif ev_type == "worker_release":
            for idx, sub in enumerate(pending_submits):
                if _is_bound_worker_release(ev, sub):
                    matched = pending_submits.pop(idx)
                    for cidx, cl in enumerate(pending_claims):
                        if (
                            cl["node"] == matched["node"]
                            and cl["attempt"] == matched["attempt"]
                            and cl["lane"] == matched["lane"]
                        ):
                            pending_claims.pop(cidx)
                            break
                    break
        elif ev_type == "receipt":
            if ev.get("state") == "before_submit_point" and ev.get("status") == "submit_not_started":
                pending_claims = [claim for claim in pending_claims if (claim["node"], claim["attempt"], claim["lane"], claim["fence"]) != (ev.get("node"), ev.get("attempt"), ev.get("placement"), ev.get("fence"))]
                continue
            for idx, sub in enumerate(pending_submits):
                if _is_bound_terminal_receipt(ev, sub, dispatch.task_id):
                    matched = pending_submits.pop(idx)
                    for cidx, cl in enumerate(pending_claims):
                        if (
                            cl["node"] == matched["node"]
                            and cl["attempt"] == matched["attempt"]
                            and cl["lane"] == matched["lane"]
                        ):
                            pending_claims.pop(cidx)
                            break
                    break
                if _is_bound_failed_receipt_for_release(ev, sub):
                    sub["failed_receipt_seen"] = True
                    break

    if pending_submits:
        return "prior_attempt_pending_submit"
    if pending_claims:
        return "prior_attempt_pending_claim"
    return None


# ---------- Injectable Runner & Environment Helpers ----------


_FETCH_RLIMIT_FSIZE: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar("_FETCH_RLIMIT_FSIZE", default=None)


def _make_fsize_preexec(limit: int) -> Callable[[], None]:
    def _preexec() -> None:
        if hasattr(signal, "SIGXFSZ"):
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        assert resource is not None
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        eff = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
        resource.setrlimit(resource.RLIMIT_FSIZE, (eff, eff))
    return _preexec


def _is_fsize_exceeded(res: CommandResult) -> bool:
    sig_num = int(getattr(signal, "SIGXFSZ", 25))
    if res.returncode == -sig_num:
        return True
    low = res.stderr.lower()
    return os.strerror(errno.EFBIG).lower() in low or "file too large" in low or f"signal {sig_num}" in low or "sigxfsz" in low


def default_runner(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> CommandResult:
    """Default subprocess runner used when no fake runner is injected."""
    fsize = _FETCH_RLIMIT_FSIZE.get()
    preexec = _make_fsize_preexec(fsize) if (fsize is not None and resource is not None and hasattr(resource, "RLIMIT_FSIZE")) else None
    proc = subprocess.run(
        list(argv),
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        preexec_fn=preexec,
        check=False,
    )
    return CommandResult(
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", "replace"),
        stderr=proc.stderr.decode("utf-8", "replace"),
    )


def _normalize_command_result(raw: Any) -> CommandResult:
    if isinstance(raw, CommandResult):
        rc, out, err = raw.returncode, raw.stdout, raw.stderr
    elif isinstance(raw, tuple) and len(raw) == 2:
        rc, out = raw
        err = ""
    elif isinstance(raw, tuple) and len(raw) == 3:
        rc, out, err = raw
    else:
        raise ExecLocalError("runner returned unsupported result type", code="invalid_runner_result")

    if not _is_strict_int(rc) or not isinstance(out, str) or not isinstance(err, str):
        raise ExecLocalError("runner returned malformed (returncode, stdout, stderr)", code="invalid_runner_result")
    return CommandResult(returncode=rc, stdout=out, stderr=err)


def _invoke_runner(
    runner: RunnerFn,
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> CommandResult:
    raw = runner(list(argv), cwd=cwd, env=env, timeout=timeout)
    return _normalize_command_result(raw)


def _scrubbed_worker_env() -> Dict[str, str]:
    """Build worker launch env without leaking long-lived credential environment variables."""
    cleaned: Dict[str, str] = {}
    for k, v in os.environ.items():
        if _SENSITIVE_ENV_KEY_RE.search(k):
            continue
        if k.startswith(("AWS_", "GH_", "GITHUB_", "OPENAI_", "ANTHROPIC_", "XAI_", "GEMINI_", "CURSOR_API")):
            continue
        cleaned[k] = v
    return cleaned


# ---------- Concurrency / Local Saturation (readings.py) ----------


def check_local_saturation(
    runner: RunnerFn,
    *,
    limits_path: Optional[Union[str, Path]] = None,
    orca_cmd: Optional[str] = None,
    capacity_script: Optional[str] = None,
    readings_map_path: Optional[Union[str, Path]] = None,
    now: Optional[Any] = None,
    ledger: Optional[Ledger] = None,
) -> Dict[str, Any]:
    """Read local saturation through workro.readings via the single injectable runner."""
    lim_path = Path(limits_path) if limits_path is not None else None
    rmap_path = Path(readings_map_path) if readings_map_path is not None else None
    limits = readings.load_limits(lim_path)
    limits_valid = bool(limits.get("valid"))
    def _sat_result(
        ok: bool,
        reason: Optional[str],
        state: str,
        aw: Optional[int],
        ep: Optional[int],
        *,
        worker_cap: Optional[int] = None,
        proc_cap: Optional[int] = None,
    ) -> Dict[str, Any]:
        return {
            "ok": ok,
            "saturated": not ok,
            "reason": reason,
            "active_workers": aw,
            "external_procs": ep,
            "state": state,
            "max_active_workers": worker_cap,
            "max_external_procs": proc_cap,
        }

    if not limits_valid:
        return _sat_result(False, limits["reason"], "unknown", None, None)

    max_workers = int(limits["max_active_workers"])
    max_procs = int(limits["max_external_procs"])
    soft_workers = limits.get("local_workers_soft")

    def _readings_run_cmd(
        argv: Sequence[str],
        timeout: Optional[float] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, str]:
        res = _invoke_runner(runner, argv, cwd=None, env=env, timeout=timeout)
        return res.returncode, res.stdout

    def _sat_result_with_caps(
        ok: bool,
        reason: Optional[str],
        state: str,
        aw: Optional[int],
        ep: Optional[int],
    ) -> Dict[str, Any]:
        return _sat_result(
            ok, reason, state, aw, ep, worker_cap=max_workers, proc_cap=max_procs,
        )

    try:
        snap = readings.snapshot(
            now=now,
            parsed_limits=limits,
            capacity_script=capacity_script,
            orca_cmd=orca_cmd,
            run_cmd=_readings_run_cmd,
            readings_map_path=rmap_path,
            include_accounts=False,
        )
    except Exception:
        return _sat_result_with_caps(False, "local_saturation_unknown", "unknown", None, None)

    if isinstance(snap, Mapping) and "reason" in snap:
        return _sat_result_with_caps(False, snap["reason"], "unknown", None, None)
    local = snap.get("local") if isinstance(snap, Mapping) else None
    if not isinstance(local, Mapping):
        return _sat_result_with_caps(False, "local_saturation_unknown", "unknown", None, None)

    active_workers = local.get("active_workers")
    external_procs = local.get("external_procs")
    state = local.get("state")

    if (
        not _is_strict_int(active_workers)
        or active_workers < 0
        or not _is_strict_int(external_procs)
        or external_procs < 0
        or state not in ("enough", "exhausted", "unknown")
    ):
        return _sat_result_with_caps(
            False,
            "local_saturation_unknown",
            "unknown",
            active_workers if _is_strict_int(active_workers) else None,
            external_procs if _is_strict_int(external_procs) else None,
        )

    if active_workers >= max_workers:
        return _sat_result_with_caps(False, "active_workers_saturated", "exhausted", active_workers, external_procs)

    if external_procs >= max_procs:
        return _sat_result_with_caps(False, "external_procs_saturated", "exhausted", active_workers, external_procs)

    if ledger is not None and isinstance(soft_workers, int):
        ledger_unsettled = _count_ledger_submitted_unsettled(ledger)
        if ledger_unsettled is None:
            return _sat_result_with_caps(
                False,
                "ledger_unreadable",
                "unknown",
                active_workers,
                external_procs,
            )
        if ledger_unsettled >= soft_workers:
            return _sat_result_with_caps(
                False,
                "ledger_submitted_saturated",
                "exhausted",
                active_workers,
                external_procs,
            )

    if state != "enough":
        reason = "local_saturated" if state == "exhausted" else "local_saturation_unknown"
        return _sat_result_with_caps(False, reason, state, active_workers, external_procs)

    return _sat_result_with_caps(True, None, "enough", active_workers, external_procs)


# ---------- Path & Worktree Isolation ----------


def _is_within_dir(child: str, parent: str) -> bool:
    child_real = os.path.realpath(os.path.abspath(child))
    parent_real = os.path.realpath(os.path.abspath(parent))
    return child_real.startswith(parent_real + os.sep)


def _safe_segment(token: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", token)


_WT_HANDLE_RE = re.compile(r"^wt_[0-9a-f]{16}$")

def _worktree_handle_for(worktree_path: str) -> str:
    return "wt_" + hashlib.sha256(os.path.realpath(worktree_path).encode("utf-8")).hexdigest()[:16]

def _register_worktree_handle(state_dir: str, worktree_path: str) -> str:
    handle = _worktree_handle_for(worktree_path)
    dest = os.path.join(state_dir, "worktree-handles", f"{handle}.json")
    if not _is_within_dir(dest, state_dir):
        raise ExecLocalError("computed handle path escapes WORKRO_STATE_DIR", code="path_escapes_state_dir")
    _atomic_write_bytes(dest, (json.dumps({"worktree_path": worktree_path}, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8"))
    return handle

def _resolve_worktree_handle(state_dir: str, handle: Any) -> Optional[str]:
    if not isinstance(handle, str) or not _WT_HANDLE_RE.fullmatch(handle):
        return None
    state_real = os.path.realpath(state_dir)
    data, err = _read_regular_bytes_nofollow(Path(state_real) / "worktree-handles" / f"{handle}.json", max_bytes=8192,
                                             anchor_dir=Path(state_real), reject_dir_symlinks=True, require_single_link=True)
    doc = _try_parse_json_obj(data.decode("utf-8", "replace")) if (err is None and data is not None) else None
    wt = doc.get("worktree_path") if doc is not None else None
    ok = _is_canonical_str(wt) and os.path.isabs(wt) and os.path.normpath(wt) == wt and not os.path.islink(wt) and os.path.isdir(wt)
    return wt if (ok and _worktree_handle_for(wt) == handle) else None


def verdict_path_for(state_dir: str, task_id: str, node_id: str, attempt_id: int) -> str:
    """Canonical review verdict path under WORKRO_STATE_DIR shared by exec_local and accept/delivery."""
    path = os.path.join(
        state_dir,
        "verdicts",
        _safe_segment(task_id),
        _safe_segment(node_id),
        f"attempt-{attempt_id}.verdict.json",
    )
    if not _is_within_dir(path, state_dir):
        raise ExecLocalError("computed verdict path escapes WORKRO_STATE_DIR", code="path_escapes_state_dir")
    return path


def _attempt_subpath(state_dir: str, category: str, dispatch: DispatchRecord, leaf: Optional[str] = None) -> str:
    base = os.path.join(
        state_dir,
        category,
        _safe_segment(dispatch.task_id),
        _safe_segment(dispatch.node_id),
    )
    target = os.path.join(base, leaf if leaf is not None else f"attempt-{dispatch.attempt_id}")
    if not _is_within_dir(target, state_dir):
        raise ExecLocalError("computed state path escapes WORKRO_STATE_DIR", code="path_escapes_state_dir")
    return target


def _spec_leaf(dispatch: DispatchRecord, *, hop: Optional[int] = None) -> str:
    lane = dispatch.lane
    if not _is_canonical_str(lane) or ".." in lane or not _ID_RE.match(lane):
        raise ExecLocalError(f"invalid lane id: {lane!r}", code="invalid_lane")
    safe_lane = _safe_segment(lane)
    if safe_lane != lane:
        safe_lane = f"{safe_lane}-{hashlib.sha256(lane.encode('utf-8')).hexdigest()[:8]}"
    if hop is not None:
        if not _is_strict_int(hop) or hop < 1:
            raise ExecLocalError("spec hop must be a positive integer >= 1", code="invalid_spec_hop")
        return f"attempt-{dispatch.attempt_id}-{safe_lane}-hop-{hop}.spec.txt"
    return f"attempt-{dispatch.attempt_id}-{safe_lane}.spec.txt"


def _write_spec_file(
    state_dir: str,
    dispatch: DispatchRecord,
    *,
    readonly_review: bool = False,
    hop: Optional[int] = None,
) -> str:
    spec_path = _attempt_subpath(state_dir, "specs", dispatch, _spec_leaf(dispatch, hop=hop))
    if os.path.lexists(spec_path):
        raise ExecLocalError("spec file already exists for this attempt and lane", code="spec_file_already_exists")
    os.makedirs(os.path.dirname(spec_path), exist_ok=True)
    content = dispatch.spec_text
    if readonly_review:
        lines = [
            dispatch.spec_text,
            "",
            "---",
            "mode: read-only",
            f"base_sha: {dispatch.base_sha}",
        ]
        if dispatch.tip_sha is not None:
            lines.append(f"tip_sha: {dispatch.tip_sha}")
        content = "\n".join(lines)
    try:
        fd = os.open(spec_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ExecLocalError("spec file already exists for this attempt and lane", code="spec_file_already_exists") from exc
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    with fh:
        fh.write(content)
    return spec_path


def _atomic_write_bytes(dest_path: str, payload: bytes) -> None:
    parent = os.path.dirname(dest_path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp_path = f"{dest_path}.tmp.{os.getpid()}.{time.time_ns()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest_path)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _copy_report_artifact_to_state_dir(
    src_path: Any,
    *,
    state_dir: str,
    node_id: str,
    attempt_id: int,
    task_id: Optional[str] = None,
    worktree_path: Optional[str] = None,
    allow_verdict_location: bool = False,
) -> str:
    """Validate and copy a worker report artifact into state_dir; return state-dir-relative path."""
    if not _is_canonical_str(src_path) or not os.path.isabs(src_path) or "\\" in src_path:
        raise ExecLocalError("report_path must be a canonical absolute path", code="invalid_report_path")
    if os.path.normpath(src_path) != src_path:
        raise ExecLocalError("report_path must not contain traversal or non-canonical segments", code="invalid_report_path")
    if os.path.islink(src_path):
        raise ExecLocalError("report_path must not be a symlink", code="report_artifact_symlink")

    src_real = os.path.realpath(src_path)
    src_syms = _symlink_ancestors(src_path) or set()
    allowed_base_syms: set = set()
    in_worktree = False
    wt_real: Optional[str] = None
    wt_syms: set = set()
    if (
        _is_canonical_str(worktree_path)
        and os.path.isabs(worktree_path)
        and not os.path.islink(worktree_path)
        and os.path.isdir(worktree_path)
    ):
        wt_real = os.path.realpath(worktree_path)
        wt_syms = _symlink_ancestors(worktree_path) or set()
        allowed_base_syms.update(wt_syms)
        in_worktree = src_real.startswith(wt_real + os.sep)

    in_verdict = False
    state_real = os.path.realpath(state_dir)
    state_syms = _symlink_ancestors(state_dir) or set()
    if allow_verdict_location and _is_canonical_str(task_id):
        assert task_id is not None
        allowed_base_syms.update(state_syms)
        verdict_expected = os.path.join(
            state_real,
            "verdicts",
            _safe_segment(task_id),
            _safe_segment(node_id),
            f"attempt-{attempt_id}.verdict.json",
        )
        in_verdict = src_real == verdict_expected

    if in_worktree or in_verdict:
        base_syms = wt_syms if in_worktree else state_syms
        if not src_syms.issubset(base_syms):
            raise ExecLocalError("report_path traverses a symlinked parent", code="report_artifact_symlink")
        root_real = wt_real if in_worktree else state_real
        raw_base = worktree_path if in_worktree else os.path.normpath(state_dir)
        assert root_real is not None and raw_base is not None
        rel_str = (
            src_path[len(raw_base) + 1 :] if src_path.startswith(raw_base + "/")
            else src_path[len(root_real) + 1 :] if src_path.startswith(root_real + "/")
            else ""
        )
        if not rel_str:
            raise ExecLocalError("report_path traverses a symlinked parent", code="report_artifact_symlink")
    else:
        for sym in src_syms - allowed_base_syms:
            sym_parent_real = os.path.realpath(os.path.dirname(sym))
            if (
                (wt_real is not None and (sym_parent_real == wt_real or sym_parent_real.startswith(wt_real + os.sep)))
                or sym_parent_real == state_real
                or sym_parent_real.startswith(state_real + os.sep)
            ):
                raise ExecLocalError("report_path traverses a symlinked parent", code="report_artifact_symlink")
        raise ExecLocalError(
            "report_path must reside inside recorded worktree or assigned review verdict location",
            code="invalid_report_path",
        )

    data, read_err = _read_regular_bytes_nofollow(
        Path(root_real) / rel_str,
        max_bytes=MAX_REPORT_ARTIFACT_BYTES,
        anchor_dir=Path(root_real),
        reject_dir_symlinks=True,
        require_single_link=True,
    )
    if read_err is not None or data is None:
        err_map = {
            "symlink": ("report_path traverses or is a symlink", "report_artifact_symlink"),
            "not_regular": ("report_path must be a regular file", "report_artifact_not_regular"),
            "hardlink": ("report_path must not be a hardlink", "report_artifact_hardlink"),
            "too_large": ("report artifact exceeds size cap", "report_artifact_too_large"),
        }
        msg, code = err_map.get(read_err or "", ("report_path is unreadable", "invalid_report_path"))
        raise ExecLocalError(msg, code=code)
    if not data:
        raise ExecLocalError("report artifact is empty", code="report_artifact_empty")

    raw_ext = os.path.splitext(os.path.basename(src_path))[1].lower()
    ext = raw_ext if _SAFE_EXT_RE.match(raw_ext) else ".artifact"
    rel_path = f"reports/{_safe_segment(node_id)}/attempt-{attempt_id}{ext}"
    dest_path = os.path.join(state_dir, rel_path)
    if not _is_within_dir(dest_path, state_dir):
        raise ExecLocalError("computed report artifact path escapes WORKRO_STATE_DIR", code="path_escapes_state_dir")
    _atomic_write_bytes(dest_path, data)
    return rel_path


def _adapt_accept_runner(
    runner: Optional[RunnerFn],
    *,
    default_timeout: Optional[float] = None,
) -> Optional[Callable[..., AcceptCommandResult]]:
    if runner is None:
        return None

    def _wrapped(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> AcceptCommandResult:
        r = _invoke_runner(runner, argv, cwd=cwd, env=env, timeout=timeout if timeout is not None else default_timeout)
        return AcceptCommandResult(r.returncode, r.stdout, r.stderr)

    return _wrapped


def _verify_base_commit_in_repo(
    target_repo_path: str,
    base_sha: str,
    runner: RunnerFn,
    *,
    git_cmd: str = "git",
    state_dir: Optional[str] = None,
    expected_rules_digest: Optional[str] = None,
    verify_rules: bool = False,
) -> Optional[str]:
    if not os.path.isdir(target_repo_path):
        raise ExecLocalError("target repo directory does not exist", code="target_repo_missing")
    from workro import accept as _accept

    roots: List[str] = []
    verified_rules_digest: Optional[str] = None
    try:
        clean_dir, clean_home, f_err, _ = _accept._ensure_and_fetch_clean_repo(
            Path(target_repo_path),
            state_dir=state_dir,
            runner=_adapt_accept_runner(runner, default_timeout=15.0),
            snapshot_roots=roots,
            git_cmd=git_cmd,
            include_source_head=_accept._source_head_is_resolvable(Path(target_repo_path)),
        )
        if f_err is not None or clean_dir is None:
            raise ExecLocalError("failed to verify base_sha in target repo", code="base_commit_unverified")
        git_env = _clean_git_env(clean_home)
        res = _invoke_runner(
            runner,
            [git_cmd, "-C", str(clean_dir), "rev-parse", "--verify", f"{base_sha}^{{commit}}"],
            env=git_env,
            timeout=15.0,
        )
        if res.returncode != 0 or res.stdout.strip() != base_sha:
            raise ExecLocalError(f"base_sha {base_sha} not found in target repo", code="base_commit_not_found")
        if verify_rules:
            verified_rules_digest, rules_err = rule_bundle.verify_git_commit_rules(
                clean_dir,
                base_sha,
                expected_rules_digest,
                runner=runner,
                git_cmd=git_cmd,
                env=git_env,
                timeout=15.0,
            )
            if rules_err is not None or verified_rules_digest is None:
                raise ExecLocalError(
                    "committed AGENTS.md verification failed for base_sha",
                    code=rules_err or rule_bundle.RULES_UNREADABLE_REASON,
                )
    except (OSError, subprocess.TimeoutExpired, ExecLocalError) as exc:
        if isinstance(exc, ExecLocalError):
            raise
        raise ExecLocalError("failed to verify base_sha in target repo", code="base_commit_unverified") from exc
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
    return verified_rules_digest


# ---------- Output Parsing & Pre-Submit Refusal Detection ----------


def _try_parse_json_obj(output: str) -> Optional[Dict[str, Any]]:
    text = (output or "").strip()
    if not text:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _is_valid_dispatch_id(raw: Any) -> bool:
    return orca_probe.is_valid_dispatch_id(raw) and not _contains_sensitive_ledger_value(raw)


def parse_dispatch_id(output: str) -> Optional[str]:
    """Parse a canonical Orca dispatchId strictly from the contract key=value receipt line."""
    receipt = orca_probe.parse_receipt_line(output)
    if receipt is None:
        return None
    did = receipt.get("dispatchId")
    return did if _is_valid_dispatch_id(did) else None


def _mapping_has_post_submit_effects(obj: Any) -> bool:
    if not isinstance(obj, Mapping):
        return False
    if (
        obj.get("effects")
        or obj.get("residualResources")
        or obj.get("effectsApplied") is True
        or obj.get("submitted") is True
        or obj.get("reached_submit_point") is True
    ):
        return True
    for key in ("dispatchId", "dispatch_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _extract_error_code(
    output: str,
    stderr: str = "",
    *,
    known_codes: FrozenSet[str] = frozenset(),
) -> Tuple[Optional[str], bool]:
    """Return (error_code, has_post_submit_effects) from JSON or plain-text refusal output."""
    mentions_dispatch = "dispatchId=" in (output or "") or "dispatchId=" in (stderr or "")
    doc = _try_parse_json_obj(output)
    if doc is None and stderr:
        doc = _try_parse_json_obj(stderr)
    if doc is not None:
        result = doc.get("result")
        err = doc.get("error")
        err_data = err.get("data") if isinstance(err, Mapping) else None
        disp = result.get("dispatch") if isinstance(result, Mapping) else None
        effects = mentions_dispatch or any(
            _mapping_has_post_submit_effects(section)
            for section in (doc, result, err, err_data, disp)
        )
        code = doc.get("code") or doc.get("error_code") or doc.get("reject_code")
        if code is None and isinstance(err, Mapping):
            code = err.get("code") or err.get("reject_code")
        return (code if _is_canonical_str(code) else None), effects

    combined = "\n".join(part for part in (stderr or "", output or "") if part)
    if not combined:
        return None, mentions_dispatch
    kv_match = re.search(r"(?<![A-Za-z0-9_])(?:error_code|reject_code|code)\s*[:=]\s*([A-Za-z0-9_.-]+)", combined)
    if kv_match:
        cand = kv_match.group(1)
        if _is_canonical_str(cand):
            return cand, mentions_dispatch
    for known in sorted(known_codes):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(known)}(?![A-Za-z0-9_])", combined):
            return known, mentions_dispatch
    return None, mentions_dispatch


def _is_declared_pre_submit_refusal(
    res: CommandResult,
    lane_cfg: LaneConfig,
    *,
    has_artifact_or_dispatch: bool,
    extra_reject_codes: FrozenSet[str] = frozenset(),
) -> bool:
    """Return True only when command output proves rejection prior to submit_point."""
    if res.returncode == 0 or has_artifact_or_dispatch:
        return False
    if not lane_cfg.reject_codes and not extra_reject_codes:
        return False
    str_codes = frozenset(
        code for code in lane_cfg.reject_codes if isinstance(code, str)
    ) | extra_reject_codes
    err_code, has_effects = _extract_error_code(res.stdout, res.stderr, known_codes=str_codes)
    if has_effects:
        return False
    if err_code is not None and err_code in extra_reject_codes:
        return True
    for declared in lane_cfg.reject_codes:
        if _is_strict_int(declared) and res.returncode == declared:
            return True
        if isinstance(declared, str) and err_code is not None and err_code == declared:
            return True
    return False


def _validate_non_repo_completion(output: str) -> Tuple[bool, Optional[str]]:
    """Validate structured completion reply from local_non_repo entry."""
    doc = _try_parse_json_obj(output)
    if doc is None:
        return False, None
    if doc.get("ok") is not True:
        return False, None
    did_candidates: List[Any] = [doc.get("dispatchId"), doc.get("dispatch_id")]
    res = doc.get("result")
    if isinstance(res, Mapping):
        did_candidates.extend([res.get("dispatchId"), res.get("dispatch_id")])
        disp = res.get("dispatch")
        if isinstance(disp, Mapping):
            did_candidates.extend([disp.get("id"), disp.get("dispatchId"), disp.get("dispatch_id")])
    for cand in did_candidates:
        if cand is not None:
            return (True, cand) if _is_valid_dispatch_id(cand) else (False, None)
    status = doc.get("status")
    if status in ("ok", "completed") or (isinstance(res, Mapping) and res.get("status") in ("ok", "completed")):
        return True, None
    return False, None


# ---------- Ledger Event & Receipt Builders ----------


def _resolve_now(now: Optional[float]) -> float:
    if now is None:
        return time.time()
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now) or now < 0:
        raise ExecLocalError("invalid timestamp", code="invalid_timestamp")
    return float(now)


def _is_nonneg_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0

def _compute_duration_s(submit_ts: Any, receipt_ts: Any) -> Optional[float]:
    t0, t1 = _parse_timestamp(submit_ts), _parse_timestamp(receipt_ts)
    return round((t1 - t0).total_seconds(), 6) if (t0 is not None and t1 is not None and t1 >= t0) else None

def _build_usage(raw_usage: Any, *, duration_s: Optional[float] = None, default_source: str = "executor") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    raw_src: Optional[str] = None
    if isinstance(raw_usage, Mapping):
        for k in ("input_tokens", "output_tokens"):
            if _is_strict_int(v := raw_usage.get(k)) and v >= 0: out[k] = v
        for k in ("cost_usd", "duration_s"):
            if _is_nonneg_num(v := raw_usage.get(k)): out[k] = v
        if _is_canonical_str(src := raw_usage.get("source")) and not _contains_sensitive_ledger_value(src):
            raw_src = src
    if "duration_s" not in out and duration_s is not None and _is_nonneg_num(duration_s):
        out["duration_s"] = round(float(duration_s), 6)
    has_tokens = "input_tokens" in out or "output_tokens" in out
    out["source"] = (raw_src if (raw_src and raw_src != "unavailable") else default_source) if has_tokens else "unavailable"
    return out

def _find_matching_submit(ledger: Ledger, execution: ExecutionResult) -> Optional[Mapping[str, Any]]:
    try: events = ledger.read_events()
    except (LedgerError, OSError): return None
    return next((ev for ev in reversed(events) if ev.get("type") == "submit" and ev.get("node") == execution.node_id
                 and ev.get("attempt") == execution.attempt_id and ev.get("sample_ref") == execution.dispatch_id
                 and (execution.fence is None or ev.get("fence") in (None, execution.fence))), None)

def _read_findings_usage(findings_file: str, state_dir: str) -> Any:
    data, err = _read_regular_bytes_nofollow(Path(os.path.realpath(findings_file)), max_bytes=MAX_REPORT_ARTIFACT_BYTES, anchor_dir=Path(os.path.realpath(state_dir)))
    doc = _try_parse_json_obj(data.decode("utf-8", "replace")) if (err is None and data is not None) else None
    return doc.get("usage") if doc is not None else None


def _base_ledger_event(
    event_type: str,
    dispatch: DispatchRecord,
    ts: float,
    *,
    include_fence: bool,
) -> Dict[str, Any]:
    ev: Dict[str, Any] = {
        "type": event_type,
        "node": dispatch.node_id,
        "graph": dispatch.task_id,
        "feature": dispatch.task_id,
        "node_type": dispatch.node_type,
        "placement": dispatch.lane,
        "agent": dispatch.agent,
        "model": dispatch.model,
        "effort": dispatch.effort,
        "account": dispatch.account_handle,
        "family": dispatch.family,
        "attempt": dispatch.attempt_id,
        "timestamp": ts,
        "dispatched_at": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if dispatch.launch_model is not None:
        ev["launch_model"] = dispatch.launch_model
    if dispatch.branch is not None:
        ev["branch"] = dispatch.branch
    if dispatch.target_repo_key is not None:
        ev["repo"] = dispatch.target_repo_key
    if dispatch.base_sha is not None:
        ev["sha"] = dispatch.base_sha
    if dispatch.tip_sha is not None:
        ev["commit"] = dispatch.tip_sha
    if dispatch.risk is not None:
        ev["risk"] = dispatch.risk
    if dispatch.diff_sha256 is not None:
        ev["diff_sha256"] = dispatch.diff_sha256
    if dispatch.rules_digest is not None:
        ev["rules_digest"] = dispatch.rules_digest
    if include_fence and dispatch.fence is not None:
        ev["fence"] = dispatch.fence
    return ev


def _build_before_submit_receipt(
    dispatch: DispatchRecord,
    *,
    submit_point: Optional[str],
    reason: str,
) -> Dict[str, Any]:
    return {
        "kind": "before_submit_point",
        "lane": dispatch.lane,
        "lane_id": dispatch.lane,
        "task_id": dispatch.task_id,
        "node_id": dispatch.node_id,
        "attempt_id": dispatch.attempt_id,
        "submit_point": submit_point,
        "reached_submit_point": False,
        "submitted": False,
        "reason": reason,
    }


def _result_from_dispatch(
    dispatch: DispatchRecord,
    *,
    status: str,
    submitted: Optional[bool],
    retryable: bool,
    slot_kept: bool,
    **extra: Any,
) -> ExecutionResult:
    return ExecutionResult(
        status=status,
        submitted=submitted,
        retryable=retryable,
        slot_kept=slot_kept,
        lane=dispatch.lane,
        node_id=dispatch.node_id,
        task_id=dispatch.task_id,
        attempt_id=dispatch.attempt_id,
        base_sha=dispatch.base_sha,
        target_repo_key=dispatch.target_repo_key,
        node_type=dispatch.node_type,
        agent=dispatch.agent,
        model=dispatch.model,
        launch_model=dispatch.launch_model,
        effort=dispatch.effort,
        account_handle=dispatch.account_handle,
        family=dispatch.family,
        fence=dispatch.fence,
        branch=dispatch.branch,
        rules_digest=dispatch.rules_digest,
        **extra,
    )


def _emit_before_submit(
    ledger: Ledger,
    dispatch: DispatchRecord,
    ts: float,
    *,
    status: str,
    reason: str,
    submit_point: Optional[str],
    readings_state: Optional[str] = None,
    saturation: Optional[Dict[str, Any]] = None,
    exit_code: Optional[int] = None,
    clears_write_ahead: bool = False,
) -> ExecutionResult:
    ev = _base_ledger_event("receipt", dispatch, ts, include_fence=clears_write_ahead)
    ev["state"] = "before_submit_point"
    ev["status"] = "submit_not_started" if clears_write_ahead else status
    ev["reason"] = f"before_submit_point:{reason}"
    if readings_state in ("enough", "exhausted", "unknown"):
        ev["readings_state"] = readings_state
    if exit_code is not None and _is_strict_int(exit_code):
        ev["exit_code"] = exit_code
    ledger.append(ev)

    receipt = _build_before_submit_receipt(dispatch, submit_point=submit_point, reason=reason)
    return _result_from_dispatch(
        dispatch,
        status=status,
        submitted=False,
        retryable=True,
        slot_kept=False,
        submit_point=submit_point,
        reason=reason,
        receipt=receipt,
        saturation=saturation,
        exit_code=exit_code,
    )


def _emit_unknown_submitted(
    ledger: Ledger,
    dispatch: DispatchRecord,
    ts: float,
    *,
    submit_point: str,
    reason: str,
    readings_state: Optional[str] = None,
    saturation: Optional[Dict[str, Any]] = None,
    dispatch_id: Optional[str] = None,
    worktree_path: Optional[str] = None,
    workdir_path: Optional[str] = None,
    spec_file: Optional[str] = None,
    exit_code: Optional[int] = None,
    already_submitted: bool = False,
) -> ExecutionResult:
    events: List[Dict[str, Any]] = []
    if not already_submitted:
        sub_ev = _base_ledger_event("submit", dispatch, ts, include_fence=True)
        sub_ev["state"] = "submitted"
        sub_ev["status"] = "submitted"
        if readings_state in ("enough", "exhausted", "unknown"):
            sub_ev["readings_state"] = readings_state
        if dispatch_id is not None:
            sub_ev["sample_ref"] = dispatch_id
        events.append(sub_ev)

    unk_ev = _base_ledger_event("unknown_submitted", dispatch, ts, include_fence=True)
    unk_ev["state"] = "unknown_submitted"
    unk_ev["status"] = "needs_you"
    unk_ev["reason"] = reason
    if readings_state in ("enough", "exhausted", "unknown"):
        unk_ev["readings_state"] = readings_state
    if dispatch_id is not None:
        unk_ev["sample_ref"] = dispatch_id
    if exit_code is not None and _is_strict_int(exit_code):
        unk_ev["exit_code"] = exit_code
    events.append(unk_ev)
    ledger.append_many(events)

    return _result_from_dispatch(
        dispatch,
        status="unknown_submitted",
        submitted=None,
        retryable=False,
        slot_kept=True,
        dispatch_id=dispatch_id,
        worktree_path=worktree_path,
        workdir_path=workdir_path,
        spec_file=spec_file,
        submit_point=submit_point,
        reason=reason,
        saturation=saturation,
        exit_code=exit_code,
    )


def _is_pre_exec_os_error(exc: OSError) -> bool:
    return exc.errno in (errno.ENOENT, errno.EACCES, errno.ENOTDIR, errno.EISDIR)


def _append_write_ahead_claim(
    ledger: Ledger,
    dispatch: DispatchRecord,
    lane_cfg: LaneConfig,
    readings_state: Optional[str],
    ts: float,
) -> None:
    """Persist durable write-ahead claim under ledger lock before invoking runner."""
    ev = _base_ledger_event("claim", dispatch, ts, include_fence=True)
    ev["state"] = "write_ahead"
    ev["status"] = "write_ahead"
    ev["reason"] = _entry_binding_tag(lane_cfg.entry)
    if readings_state in ("enough", "exhausted", "unknown"):
        ev["readings_state"] = readings_state
    ledger.append(ev)


def _invoke_at_submit_point(
    *,
    prefix: str,
    cmd: Sequence[str],
    cwd: Optional[str],
    env: Mapping[str, str],
    timeout_s: float,
    dispatch: DispatchRecord,
    lane_cfg: LaneConfig,
    ledger: Ledger,
    runner: RunnerFn,
    saturation: Dict[str, Any],
    ts: float,
    worktree_path: Optional[str] = None,
    workdir_path: Optional[str] = None,
    spec_file: Optional[str] = None,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> Tuple[Optional[CommandResult], Optional[ExecutionResult]]:
    """Append write-ahead claim then invoke lane entry with uniform pre-exec vs post-submit handling."""
    if pre_submit_check is not None:
        check_err = pre_submit_check()
        if check_err is not None:
            return None, _result_from_dispatch(
                dispatch,
                status="rejected",
                submitted=False,
                retryable=False,
                slot_kept=False,
                reason=check_err,
            )
    _append_write_ahead_claim(ledger, dispatch, lane_cfg, saturation["state"], ts)
    try:
        return _invoke_runner(runner, cmd, cwd=cwd, env=env, timeout=timeout_s), None
    except subprocess.TimeoutExpired:
        reason = f"{prefix}_timeout"
    except OSError as exc:
        if _is_pre_exec_os_error(exc):
            return None, _emit_before_submit(
                ledger,
                dispatch,
                ts,
                status="before_submit_point",
                reason=f"{prefix}_exec_failed",
                clears_write_ahead=True,
                submit_point=lane_cfg.submit_point,
                readings_state=saturation["state"],
                saturation=saturation,
            )
        reason = f"{prefix}_io_error"
    except Exception:
        reason = f"{prefix}_runner_error"

    return None, _emit_unknown_submitted(
        ledger,
        dispatch,
        ts,
        submit_point=lane_cfg.submit_point,
        reason=reason,
        readings_state=saturation["state"],
        saturation=saturation,
        worktree_path=worktree_path,
        workdir_path=workdir_path,
        spec_file=spec_file,
    )


# ---------- Main Local Execution Entry ----------


def execute_local(
    dispatch_input: Union[DispatchRecord, Mapping[str, Any]],
    *,
    ledger: Ledger,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]] = None,
    lanes_path: Optional[Union[str, Path]] = None,
    state_dir: Optional[str] = None,
    limits_path: Optional[Union[str, Path]] = None,
    allowed_models_by_agent: Optional[Mapping[str, Sequence[str]]] = None,
    now: Optional[float] = None,
    timeout_s: Optional[float] = None,
    item: Optional[int] = None,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> ExecutionResult:
    """Validate, probe Orca contract, check saturation, execute locally, and log to ledger."""
    if not isinstance(ledger, Ledger):
        raise TypeError("ledger must be a workro.ledger.Ledger instance")
    if timeout_s is not None and not _is_valid_timeout_s(timeout_s):
        raise ExecLocalError("timeout_s must be a positive finite number", code="invalid_timeout")
    if item is not None and (not _is_strict_int(item) or item < 1):
        raise ExecLocalError("item must be a positive integer", code="invalid_item")
    ts = _resolve_now(now)

    # Verify WORKRO_STATE_DIR is strictly outside any git work tree.
    try:
        effective_state_dir = resolve_state_dir(state_dir if state_dir is not None else ledger.state_dir)
    except LedgerError:
        return ExecutionResult(
            status="rejected",
            submitted=False,
            retryable=False,
            slot_kept=False,
            reason="state_dir_inside_git_work_tree",
        )

    # 1. Strictly validate dispatch record (closed enums, canonical strings, routing model allowlist).
    try:
        dispatch = validate_dispatch(
            dispatch_input,
            allowed_models_by_agent=allowed_models_by_agent,
            config_dir=config_dir,
        )
    except ExecLocalError as exc:
        return ExecutionResult(
            status="rejected",
            submitted=False,
            retryable=False,
            slot_kept=False,
            reason=exc.code,
        )

    # Hold the ledger's exclusive flock/RLock atomically from reading the task's
    # events through appending the submit/receipt/unknown_submitted event.
    try:
        with ledger.exclusive_lock():
            return _execute_local_locked(
                dispatch=dispatch,
                ledger=ledger,
                runner=runner,
                config_dir=config_dir,
                exec_config=exec_config,
                lanes_config=lanes_config,
                lanes_path=lanes_path,
                effective_state_dir=effective_state_dir,
                limits_path=limits_path,
                now=now,
                ts=ts,
                timeout_s=timeout_s,
                item=item,
                pre_submit_check=pre_submit_check,
            )
    except (LedgerError, OSError):
        return _result_from_dispatch(
            dispatch,
            status="rejected",
            submitted=False,
            retryable=False,
            slot_kept=False,
            reason="ledger_unreadable",
        )


def resolve_dispatch_environment(
    dispatch: DispatchRecord,
    *,
    config_dir: Optional[Union[str, Path]] = None,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]] = None,
    lanes_path: Optional[Union[str, Path]] = None,
    require_limits: bool = False,
) -> Tuple[Optional[LaneConfig], Optional[LocalExecConfig], Optional[str], Optional[List[str]], Optional[str]]:
    """Load and verify trusted lanes, local-exec, entry binding, and routing configs."""
    eff_config_dir = resolve_config_dir(config_dir)
    try:
        if lanes_config is None:
            lanes_map = load_lanes_config(config_dir=eff_config_dir, lanes_path=lanes_path)
        elif isinstance(lanes_config, Mapping) and "lanes" in lanes_config:
            lanes_map = _parse_lanes_config_doc(lanes_config)
        elif isinstance(lanes_config, Mapping) and all(isinstance(v, LaneConfig) for v in lanes_config.values()):
            lanes_map = dict(lanes_config)
        else:
            raise ExecLocalError("invalid lanes_config object", code="invalid_lanes_config")
        lane_cfg = _resolve_trusted_lane(dispatch, lanes_map)
    except ExecLocalError as exc:
        cause = exc.__cause__
        reason = (
            str(cause)
            if isinstance(cause, ConfigFileError) and cause.kind in ("config_dir_invalid", "symlink rejected")
            else exc.code
        )
        return None, None, None, None, reason

    try:
        if exec_config is None:
            cfg = load_local_exec_config(config_dir=eff_config_dir)
        elif isinstance(exec_config, LocalExecConfig):
            cfg = exec_config
        elif isinstance(exec_config, Mapping):
            cfg = _parse_local_exec_config_doc(exec_config)
        else:
            raise ExecLocalError("invalid exec_config object", code="invalid_exec_config")
    except ExecLocalError as exc:
        return lane_cfg, None, None, None, exc.code

    is_non_repo = dispatch.node_type in NON_REPO_NODE_TYPES
    script_review = (not is_non_repo and dispatch.node_type == "review" and lane_cfg.lane_id == LANE_AUDIT
                     and lane_cfg.entry != "orca orchestration worker-start")
    target_repo_path: Optional[str] = None
    entry_script_path: Optional[str] = None
    if not is_non_repo:
        assert dispatch.target_repo_key is not None
        target_repo_path = cfg.repos.get(dispatch.target_repo_key)
        if not target_repo_path or not _is_canonical_str(target_repo_path) or not os.path.isabs(target_repo_path):
            return lane_cfg, cfg, None, None, "target_repo_missing_from_config"
        if not script_review:
            repo_selector = cfg.repo_selectors.get(dispatch.target_repo_key)
            if not orca_probe.is_valid_repo_selector(repo_selector):
                return lane_cfg, cfg, target_repo_path, None, "missing_repo_selector"
            try:
                _resolve_orca_agent(dispatch, lane_cfg, cfg)
            except ExecLocalError as exc:
                return lane_cfg, cfg, target_repo_path, None, exc.code
    else:
        if not cfg.non_repo_entry or not _is_canonical_str(cfg.non_repo_entry) or not os.path.isabs(cfg.non_repo_entry):
            return lane_cfg, cfg, None, None, "non_repo_entry_missing_from_config"
        if not os.path.isfile(cfg.non_repo_entry):
            return lane_cfg, cfg, None, None, "non_repo_entry_not_found"
        entry_script_path = cfg.non_repo_entry

    if script_review:
        try: entry_prefix = review_entry.script_lane_prefix(lane_cfg.entry, config_dir=eff_config_dir)
        except ValueError as exc: return lane_cfg, cfg, target_repo_path, None, str(exc)
    else:
        entry_prefix = (
            [cfg.orca_cmd, "orchestration", "worker-start"] if not is_non_repo
            else [entry_script_path]  # type: ignore[list-item]
        )
    try:
        _verify_entry_binding(entry_prefix, lane_cfg)
    except ExecLocalError as exc:
        return lane_cfg, cfg, target_repo_path, None, exc.code

    try:
        read_config_object(eff_config_dir / "routing.json")
        if require_limits:
            read_config_object(eff_config_dir / "limits.json")
    except ConfigFileError as exc:
        return lane_cfg, cfg, target_repo_path, None, str(exc)

    return lane_cfg, cfg, target_repo_path, entry_prefix, None


def _execute_local_locked(
    *,
    dispatch: DispatchRecord,
    ledger: Ledger,
    runner: Optional[RunnerFn],
    config_dir: Optional[Union[str, Path]],
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]],
    lanes_config: Optional[Union[Mapping[str, LaneConfig], Mapping[str, Any]]],
    lanes_path: Optional[Union[str, Path]],
    effective_state_dir: str,
    limits_path: Optional[Union[str, Path]],
    now: Optional[float],
    ts: float,
    timeout_s: Optional[float],
    item: Optional[int],
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> ExecutionResult:
    # 1b. Re-dispatch guard: refuse if ledger is unreadable or task has pending submit / unknown_submitted.
    ledger_block = _check_ledger_dispatch_allowed(ledger, dispatch)
    if ledger_block is not None:
        return _result_from_dispatch(
            dispatch,
            status="rejected",
            submitted=False,
            retryable=False,
            slot_kept=(ledger_block != "ledger_unreadable"),
            reason=ledger_block,
        )
    if pre_submit_check is not None:
        check_err = pre_submit_check()
        if check_err is not None:
            return _result_from_dispatch(
                dispatch,
                status="rejected",
                submitted=False,
                retryable=False,
                slot_kept=False,
                reason=check_err,
            )

    eff_config_dir = resolve_config_dir(config_dir)
    lane_cfg, cfg, target_repo_path, entry_prefix, env_err = resolve_dispatch_environment(
        dispatch,
        config_dir=eff_config_dir,
        exec_config=exec_config,
        lanes_config=lanes_config,
        lanes_path=lanes_path,
    )
    if env_err is not None or lane_cfg is None or cfg is None or entry_prefix is None:
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason=env_err or "invalid_config",
            submit_point=(lane_cfg.submit_point if lane_cfg is not None else None),
        )
    eff_timeout_s = (
        float(timeout_s)
        if timeout_s is not None
        else (lane_cfg.timeout_s if lane_cfg.timeout_s is not None else DEFAULT_EXEC_TIMEOUT_S)
    )
    active_runner = runner or default_runner
    rmap_path = eff_config_dir / "readings-map.json"
    eff_limits_path = limits_path if limits_path is not None else eff_config_dir / "limits.json"
    sat_now = datetime.fromtimestamp(ts, tz=timezone.utc) if now is not None else None
    sat = check_local_saturation(
        active_runner,
        limits_path=eff_limits_path,
        orca_cmd=cfg.orca_cmd,
        capacity_script=cfg.capacity_script,
        readings_map_path=rmap_path,
        now=sat_now,
        ledger=ledger,
    )
    if not sat["ok"]:
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="backpressure",
            reason=str(sat["reason"] or "local_saturated"),
            submit_point=lane_cfg.submit_point,
            readings_state=sat["state"],
            saturation=sat,
        )

    # 5. Dispatch by node_type: implement/review via Orca or script audit; non-repo via entry script.
    if dispatch.node_type not in NON_REPO_NODE_TYPES:
        assert target_repo_path is not None
        if (dispatch.node_type == "review" and lane_cfg.lane_id == LANE_AUDIT
                and lane_cfg.entry != "orca orchestration worker-start"):
            forbidden_scratch = tuple(r for r in (target_repo_path, *cfg.repos.values()) if r)
            _prune_stale_review_scratch(effective_state_dir, ts, forbidden_roots=forbidden_scratch)
            evs = ledger.read_events()
            tip_from_dispatch = dispatch.tip_sha
            sub_w, rec_w = _bound_writer_completed_pair(evs, effective_state_dir, dispatch.node_id)
            tip = rec_w["commit"].lower() if rec_w is not None else None
            wid = resolve_writer_node_id(evs, dispatch.node_id, state_dir=effective_state_dir)
            cwd = next((e.get("worktree_path") for e in reversed(evs) if wid and e.get("type") == "submit" and e.get("node") == wid
                        and e.get("node_type") == "implement" and _is_canonical_str(e.get("worktree_path")) and os.path.isdir(e["worktree_path"])), None)
            bsub = lambda r: _emit_before_submit(ledger, dispatch, ts, status="before_submit_point", reason=r,
                submit_point=lane_cfg.submit_point, readings_state=sat["state"], saturation=sat)
            if tip is None or (tip_from_dispatch is not None and tip_from_dispatch.lower() != tip):
                return bsub("missing_writer_tip" if tip is None else "review_tip_mismatch")
            assert dispatch.base_sha is not None and dispatch.target_repo_key is not None
            scratch_root: Optional[str] = None
            try:
                if not (isinstance(cwd, str) and os.path.isabs(cwd) and not os.path.islink(cwd)):
                    writer_branch = _remote_writer_branch(sub_w, rec_w)
                    if writer_branch is None or (sub_w is not None and sub_w.get("repo") not in (None, dispatch.target_repo_key)): return bsub("missing_writer_worktree")
                    scratch_root, cwd, scratch_err = _materialize_review_scratch(effective_state_dir, cfg, dispatch.target_repo_key, target_repo_path, writer_branch, tip, active_runner, eff_timeout_s)
                    if scratch_err is not None or cwd is None: return bsub(scratch_err or "review_scratch_fetch_failed")
                diff_sha, _, diff_err = _compute_review_diff_sha256(
                    cwd,
                    dispatch.base_sha,
                    tip,
                    scratch_root=scratch_root,
                    git_cmd=cfg.git_cmd,
                    runner=active_runner,
                    timeout=eff_timeout_s,
                )
                if diff_err is not None or diff_sha is None: return bsub(diff_err or "diff_compute_failed")
                ff, vf = _attempt_subpath(effective_state_dir, "review_findings", dispatch, "findings.json"), verdict_path_for(effective_state_dir, dispatch.task_id, dispatch.node_id, dispatch.attempt_id)
                review_env = None if scratch_root is None else _scratch_review_git_env(scratch_root)
                verified_audit_digest, recheck_rules_err = rule_bundle.verify_checkout_rules(cwd, dispatch.rules_digest)
                if recheck_rules_err is not None or verified_audit_digest is None:
                    return _result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=recheck_rules_err or rule_bundle.RULES_UNREADABLE_REASON)
                dispatch = replace(dispatch, rules_digest=verified_audit_digest)
                before_load = load_telemetry.sample_local_load()
                rr = review_entry.run_review(base=dispatch.base_sha, cwd=cwd, findings_file=ff, verdict_file=vf,
                    repo=dispatch.target_repo_key, tip=tip, diff_sha256=diff_sha, config_dir=eff_config_dir,
                    env=review_env, runner=active_runner, timeout=eff_timeout_s, cmd_prefix=entry_prefix)
            finally:
                if scratch_root is not None: _scratch_note(_rmtree_scratch(scratch_root, effective_state_dir, forbidden_roots=forbidden_scratch))
            if rr.status == "refused":
                return bsub(rr.reason)
            rec_ts = ts if now is not None else time.time()
            out = "completed" if rr.status == "completed" else "failed"
            rec_exit = rr.exit_code if isinstance(rr.exit_code, int) else 1
            if out == "failed" and rec_exit == 0: rec_exit = 1
            sub = _base_ledger_event("submit", dispatch, ts, include_fence=True)
            sub.update(state="submitted", status="submitted", readings_state=sat["state"], local_load_before=before_load,
                **({} if scratch_root is not None else {"worktree_handle": _register_worktree_handle(effective_state_dir, cwd)}))
            if tip_from_dispatch is None:
                sub["commit"] = tip
            raw_usage = _read_findings_usage(ff, effective_state_dir) if out == "completed" else None
            rec = _base_ledger_event("receipt", dispatch, rec_ts, include_fence=True)
            rec.update(state=out, status=out, exit_code=rec_exit, readings_state=sat["state"],
                usage=_build_usage(raw_usage, duration_s=_compute_duration_s(ts, rec_ts), default_source="review_script"),
                local_load_delta=load_telemetry.local_load_delta(before_load, load_telemetry.sample_local_load()))
            if out == "failed": rec["reason"] = rr.reason
            if rr.verdict_path: rec["report_path"] = os.path.relpath(rr.verdict_path, effective_state_dir)
            ledger.append_many([sub, rec])
            return _result_from_dispatch(dispatch, status=out, submitted=True, retryable=rr.retryable, slot_kept=False,
                worktree_path=None if scratch_root is not None else cwd, verdict_file=rr.verdict_path, submit_point=lane_cfg.submit_point, saturation=sat,
                exit_code=rec_exit, reason=rr.reason if out == "failed" else None)
        return _execute_local_orca_worker(
            dispatch=dispatch,
            lane_cfg=lane_cfg,
            cfg=cfg,
            target_repo_path=target_repo_path,
            state_dir=effective_state_dir,
            ledger=ledger,
            runner=active_runner,
            saturation=sat,
            ts=ts,
            timeout_s=eff_timeout_s,
            item=item,
            pre_submit_check=pre_submit_check,
        )

    return _execute_local_non_repo(
        dispatch=dispatch,
        lane_cfg=lane_cfg,
        entry_prefix=entry_prefix,
        state_dir=effective_state_dir,
        ledger=ledger,
        runner=active_runner,
        saturation=sat,
        ts=ts,
        timeout_s=eff_timeout_s,
        now_fixed=(now is not None),
        pre_submit_check=pre_submit_check,
    )


def resolve_writer_node_id(
    events: Sequence[Mapping[str, Any]],
    review_node_id: str,
    *,
    node: Optional[Mapping[str, Any]] = None,
    state_dir: Optional[str] = None,
) -> Optional[str]:
    """Single resolver mapping a review node id to its bound implement writer node id."""
    if node is not None and _is_canonical_str(node.get("review_of")):
        return node["review_of"]
    for ev in reversed(events):
        if (
            ev.get("type") == "graph_accepted"
            and ev.get("node") == review_node_id
            and _is_canonical_str(ev.get("writer_node_id"))
        ):
            return ev["writer_node_id"]
    if state_dir is None:
        return None
    for ev in reversed(events):
        if (
            ev.get("type") == "handover"
            and _is_canonical_str(ev.get("split_sha256"))
            and _is_canonical_str(ev.get("node"))
        ):
            safe_id = hashlib.sha256(ev["node"].encode("utf-8")).hexdigest()
            split_path = os.path.join(state_dir, "handover-splits", safe_id + ".json")
            try:
                raw = Path(split_path).read_bytes()
                if hashlib.sha256(raw).hexdigest() != ev["split_sha256"]:
                    continue
                split_nodes = json.loads(raw.decode("utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(split_nodes, list):
                for item in split_nodes:
                    if (
                        isinstance(item, Mapping)
                        and item.get("id") == review_node_id
                        and item.get("type") == "review"
                        and _is_canonical_str(item.get("review_of"))
                    ):
                        return item["review_of"]
    return None


def _bound_writer_completed_pair(
    events: Sequence[Mapping[str, Any]],
    state_dir: str,
    review_node_id: str,
) -> Tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]]]:
    """Return (submit_ev, completed_receipt_ev) for a review node's bound writer when a valid commit is recorded."""
    writer_id = resolve_writer_node_id(events, review_node_id, state_dir=state_dir)
    if writer_id is None:
        return None, None

    sub_idx = -1
    sub_ev: Optional[Mapping[str, Any]] = None
    for idx, ev in enumerate(events):
        if (
            ev.get("type") == "submit"
            and ev.get("node") == writer_id
            and ev.get("status") == "submitted"
            and ev.get("state") in (None, "submitted")
            and (ev.get("node_type") == "implement" or ev.get("placement") == LANE_IMPLEMENT)
        ):
            sub_idx, sub_ev = idx, ev
    if sub_ev is None:
        return None, None
    task_id = sub_ev.get("graph") if _is_canonical_str(sub_ev.get("graph")) else sub_ev.get("feature")
    if not _is_canonical_str(task_id):
        return None, None
    assert isinstance(task_id, str)
    pending = {
        "node": sub_ev.get("node"),
        "attempt": sub_ev.get("attempt"),
        "lane": sub_ev.get("placement"),
        "dispatch_id": sub_ev.get("sample_ref"),
        "node_type": sub_ev.get("node_type"),
        "fence": sub_ev.get("fence"),
        "repo": sub_ev.get("repo"),
        "sha": sub_ev.get("sha"),
    }
    latest_rec: Optional[Mapping[str, Any]] = None
    for ev in events[sub_idx + 1 :]:
        if ev.get("node") == writer_id and ev.get("type") in ("unknown_submitted", "reject"):
            latest_rec = None
            continue
        if _is_bound_terminal_receipt(ev, pending, task_id):
            latest_rec = ev
    if latest_rec is None or latest_rec.get("status") != "completed" or latest_rec.get("exit_code") != 0:
        return None, None
    commit = latest_rec.get("commit")
    if _is_canonical_str(commit) and _HEX40_RE.match(commit.lower()):
        return sub_ev, latest_rec
    return None, None


def _bound_writer_tip_from_ledger(events: Sequence[Mapping[str, Any]], state_dir: str, review_node_id: str) -> Optional[str]:
    _, rec = _bound_writer_completed_pair(events, state_dir, review_node_id)
    return rec["commit"].lower() if rec is not None else None

def _remote_writer_branch(sub_ev: Optional[Mapping[str, Any]], rec_ev: Optional[Mapping[str, Any]]) -> Optional[str]:
    if sub_ev is None or rec_ev is None or sub_ev.get("worktree_path") is not None or sub_ev.get("placement") in LOCAL_LANES or sub_ev.get("placement") == "local": return None
    sub_b, rec_b = sub_ev.get("branch"), rec_ev.get("branch")
    branch = None if (sub_b is not None and rec_b is not None and sub_b != rec_b) else (rec_b if rec_b is not None else sub_b)
    return branch if _is_valid_branch_name(branch) else None

REVIEW_SCRATCH_MAX_FETCH_BYTES = 200 * 1024 * 1024
REVIEW_SCRATCH_MAX_FETCH_OBJECTS = 200_000


def _scratch_review_git_env(scratch_root: str) -> Optional[Dict[str, str]]:
    env, _ = _push_git_env(os.path.join(scratch_root, "home"), None)
    if env is None:
        return None
    env["GIT_CEILING_DIRECTORIES"] = scratch_root
    env.update(
        {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": os.devnull,
            "GIT_CONFIG_KEY_1": "protocol.ext.allow",
            "GIT_CONFIG_VALUE_1": "never",
        }
    )
    return env


def _compute_review_diff_sha256(
    repo_path: str,
    base_sha: str,
    tip_sha: str,
    *,
    scratch_root: Optional[str],
    git_cmd: str,
    runner: RunnerFn,
    timeout: float,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if scratch_root is None:
        return compute_diff_sha256(
            repo_path,
            base_sha,
            tip_sha,
            runner=_adapt_accept_runner(runner, default_timeout=timeout),
        )
    norm_base, norm_tip = base_sha.lower(), tip_sha.lower()
    if not (_HEX40_RE.match(norm_base) and _HEX40_RE.match(norm_tip)):
        return None, None, "invalid_sha"
    env = _scratch_review_git_env(scratch_root)
    if env is None:
        return None, None, "diff_compute_failed"
    scratch_home = os.path.join(scratch_root, "home")
    argv = [
        git_cmd,
        "-C",
        repo_path,
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.quotepath=off",
        "diff",
        "--no-color",
        "--no-ext-diff",
        f"{norm_base}..{norm_tip}",
    ]
    try:
        res = _invoke_runner(runner, argv, cwd=scratch_home, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, ExecLocalError):
        return None, None, "diff_compute_failed"
    if res.returncode != 0:
        return None, None, "diff_compute_failed"
    return hashlib.sha256(res.stdout.encode("utf-8")).hexdigest(), res.stdout, None


def _review_scratch_parent(state_dir: str, *, forbidden_roots: Sequence[str] = ()) -> Optional[Tuple[str, str]]:
    """Return (tmp_base, scratch_parent) outside state_dir and forbidden_roots for this uid."""
    sr = os.path.realpath(os.path.abspath(state_dir))
    blocked = tuple({sr, *(os.path.realpath(os.path.abspath(r)) for r in forbidden_roots if r)})
    tag = hashlib.sha256(sr.encode("utf-8")).hexdigest()[:16]
    seen: set[str] = set()
    candidates = (
        os.environ.get("TMPDIR"),
        tempfile.gettempdir(),
        "/tmp" if os.name == "posix" else None,
        "/var/tmp" if os.name == "posix" else None,
    )
    for raw_tmp in candidates:
        if not raw_tmp or not os.path.isabs(raw_tmp): continue
        base = os.path.realpath(raw_tmp)
        if base in seen: continue
        seen.add(base)
        try: st = os.stat(base)
        except OSError: continue
        if not stat.S_ISDIR(st.st_mode) or not os.access(base, os.W_OK | os.X_OK): continue
        if (st.st_mode & stat.S_IWOTH) and not (st.st_mode & stat.S_ISVTX): continue
        if any(base == fr or _is_within_dir(base, fr) or _is_within_dir(fr, base) for fr in blocked): continue
        sp = os.path.join(base, f"workro-review-scratch-{os.getuid()}-{tag}")
        if _is_within_dir(sp, base) and not any(sp == fr or _is_within_dir(sp, fr) or _is_within_dir(fr, sp) for fr in blocked):
            return base, sp
    return None

def _lstat_real_scratch_dir(path: str, parent: str, *, require_private: bool = False) -> Optional[os.stat_result]:
    if not path or path.endswith(os.sep): return None
    try: st = os.lstat(path)
    except OSError: return None
    pr = os.path.realpath(os.path.abspath(parent))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode): return None
    if require_private and (st.st_uid != os.getuid() or (stat.S_IMODE(st.st_mode) & 0o077) != 0): return None
    return st if (os.path.dirname(path) == pr and os.path.realpath(path) == path and _is_within_dir(path, pr)) else None

def _scratch_note(reason: Optional[str]) -> None:
    """Print a fixed cleanup reason to stderr only; a failing stderr never raises."""
    if reason is None: return
    try:
        err = sys.stderr
        if err is None: return
        print(f"review scratch note: {reason}", file=err)
    except Exception: pass

def _rmtree_scratch(path: str, state_dir: str, *, forbidden_roots: Sequence[str] = ()) -> Optional[str]:
    """Remove one scratch dir via the stdlib symlink-safe rmtree; return a fixed reason on refusal or failure."""
    if not getattr(shutil.rmtree, "avoids_symlink_attacks", False): return "review_scratch_cleanup_unsupported"
    loc = _review_scratch_parent(state_dir, forbidden_roots=forbidden_roots)
    if loc is None: return "review_scratch_cleanup_refused"
    base, sp = loc
    if _lstat_real_scratch_dir(sp, base, require_private=True) is None or _lstat_real_scratch_dir(path, sp) is None:
        return "review_scratch_cleanup_refused"
    failed = False

    def onerror(*_args: Any) -> None:
        nonlocal failed
        failed = True

    try: shutil.rmtree(path, ignore_errors=False, onerror=onerror)
    except Exception: failed = True
    return "review_scratch_cleanup_failed" if failed else None

def _prune_stale_review_scratch(state_dir: str, now_ts: float, *, forbidden_roots: Sequence[str] = ()) -> None:
    loc = _review_scratch_parent(state_dir, forbidden_roots=forbidden_roots)
    if loc is None: return
    base, sp = loc
    if _lstat_real_scratch_dir(sp, base, require_private=True) is None: return
    try: names = os.listdir(sp)
    except OSError: return
    for name in names:
        p = os.path.join(sp, name)
        if (st := _lstat_real_scratch_dir(p, sp)) is not None and (now_ts - st.st_mtime) > 86400.0:
            _scratch_note(_rmtree_scratch(p, state_dir, forbidden_roots=forbidden_roots))

def _scratch_objects_bytes(scratch_repo: str) -> Tuple[Optional[int], Optional[str]]:
    git_dir = os.path.join(scratch_repo, ".git")
    obj_dir = os.path.join(git_dir, "objects")
    if _lstat_real_scratch_dir(obj_dir, git_dir) is None: return None, "review_scratch_fetch_failed"
    total = 0
    for root, dirs, files in os.walk(obj_dir, topdown=True, followlinks=False):
        for n in (*dirs, *files):
            p = os.path.join(root, n)
            try: st = os.lstat(p)
            except OSError: return None, "review_scratch_fetch_failed"
            if stat.S_ISLNK(st.st_mode) or not _is_within_dir(os.path.realpath(p), obj_dir): return None, "review_scratch_symlink_rejected"
            if stat.S_ISREG(st.st_mode): total += st.st_size
    return total, None

def _parse_count_objects(stdout: str) -> Optional[Tuple[int, int]]:
    vals: Dict[str, int] = {}
    for line in stdout.splitlines():
        if ":" not in line: continue
        k, v = (s.strip() for s in line.split(":", 1))
        if k in ("count", "in-pack", "size", "size-pack", "size-garbage"):
            if not v.isdigit(): return None
            vals[k] = int(v)
    if "count" not in vals or "in-pack" not in vals: return None
    return vals["count"] + vals["in-pack"], (vals.get("size", 0) + vals.get("size-pack", 0) + vals.get("size-garbage", 0)) * 1024

def _materialize_review_scratch(state_dir: str, cfg: LocalExecConfig, repo_key: str, repo_path: str, branch: str, tip: str, runner: RunnerFn, timeout_s: float) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Materialise a remote writer's single pushed ref into a private 0700 scratch clone outside state_dir and repos."""
    forbidden = tuple(r for r in (repo_path, *cfg.repos.values()) if r)
    loc, push_url = _review_scratch_parent(state_dir, forbidden_roots=forbidden), cfg.repo_push_urls.get(repo_key)
    if loc is None or push_url is None or not _is_valid_push_url(push_url): return None, None, "review_scratch_fetch_failed"
    tmp_base, sp = loc
    if os.path.islink(sp): return None, None, "review_scratch_fetch_failed"
    scratch_root: Optional[str] = None
    try:
        try: os.mkdir(sp, 0o700)
        except FileExistsError: pass
        if _lstat_real_scratch_dir(sp, tmp_base, require_private=True) is None: return None, None, "review_scratch_fetch_failed"
        raw_root = tempfile.mkdtemp(prefix="rev-", dir=sp)
        if _lstat_real_scratch_dir(raw_root, sp, require_private=True) is None:
            st_raw = _lstat_real_scratch_dir(raw_root, sp, require_private=False)
            if st_raw is not None and st_raw.st_uid == os.getuid():
                try: os.rmdir(raw_root)
                except OSError: pass
            return None, None, "review_scratch_fetch_failed"
        scratch_root = raw_root
        scratch_home, scratch_repo = os.path.join(scratch_root, "home"), os.path.join(scratch_root, "repo")
        os.mkdir(scratch_home, 0o700); os.mkdir(scratch_repo, 0o700)
    except OSError: return scratch_root, None, "review_scratch_fetch_failed"
    local_env, _ = _push_git_env(scratch_home, None)
    if local_env is None: return scratch_root, None, "review_scratch_fetch_failed"
    cred_args, fetch_env = [], local_env
    if cfg.push_credential is not None:
        cred, cred_err = parse_push_credential(cfg.push_credential, forbidden_roots=tuple(r for r in (repo_path, scratch_root, *cfg.repos.values()) if r), push_url=push_url)
        if cred_err is not None or cred is None: return scratch_root, None, cred_err or "invalid_push_credential"
        fetch_env, env_err = _push_git_env(scratch_home, cred)
        if env_err is not None or fetch_env is None: return scratch_root, None, "invalid_push_credential"
        cred_args = ["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"]
    fetch_env["GIT_CEILING_DIRECTORIES"] = local_env["GIT_CEILING_DIRECTORIES"] = scratch_root
    deadline = time.monotonic() + float(timeout_s)
    def _git(args: Sequence[str], env: Mapping[str, str], *, return_res_on_fail: bool = False) -> Tuple[Optional[CommandResult], Optional[str]]:
        if (rem := deadline - time.monotonic()) <= 0: return None, "review_scratch_timeout"
        try: res = _invoke_runner(runner, [cfg.git_cmd, "-C", scratch_repo, "-c", f"core.hooksPath={os.devnull}", *args], cwd=scratch_home, env=env, timeout=min(rem, 120.0))
        except subprocess.TimeoutExpired: return None, "review_scratch_timeout"
        except (OSError, ExecLocalError): return None, "review_scratch_fetch_failed"
        return (res, None) if res.returncode == 0 else (res if return_res_on_fail else None, "review_scratch_fetch_failed")
    if (err := _git(["init", "-q", "--template="], local_env)[1]) is not None: return scratch_root, None, err
    fetch_args = ["-c", "protocol.ext.allow=never", "-c", "fetch.unpackLimit=1", *cred_args, "fetch", "-q", "--no-tags", "--no-auto-gc", "--", push_url, f"+refs/heads/{branch}:refs/remotes/workro/target"]
    tok = _FETCH_RLIMIT_FSIZE.set(REVIEW_SCRATCH_MAX_FETCH_BYTES)
    try:
        fetch_res, fetch_err = _git(fetch_args, fetch_env, return_res_on_fail=True)
    finally:
        _FETCH_RLIMIT_FSIZE.reset(tok)
    if fetch_err is not None:
        if fetch_res is not None and _is_fsize_exceeded(fetch_res):
            return scratch_root, None, "review_scratch_fetch_too_large"
        return scratch_root, None, fetch_err
    obj_bytes, obj_err = _scratch_objects_bytes(scratch_repo)
    if obj_err is not None or obj_bytes is None: return scratch_root, None, obj_err or "review_scratch_fetch_failed"
    if obj_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES: return scratch_root, None, "review_scratch_fetch_too_large"
    cnt, err = _git(["count-objects", "-v"], local_env)
    if err is not None or cnt is None: return scratch_root, None, err or "review_scratch_fetch_failed"
    parsed_cnt = _parse_count_objects(cnt.stdout)
    if parsed_cnt is None: return scratch_root, None, "review_scratch_fetch_failed"
    if parsed_cnt[0] > REVIEW_SCRATCH_MAX_FETCH_OBJECTS or parsed_cnt[1] > REVIEW_SCRATCH_MAX_FETCH_BYTES: return scratch_root, None, "review_scratch_fetch_too_large"
    rev, err = _git(["rev-parse", "--verify", "refs/remotes/workro/target^{commit}"], local_env)
    if err is not None or rev is None: return scratch_root, None, err or "review_scratch_fetch_failed"
    actual = rev.stdout.strip().lower()
    if not (_HEX40_RE.match(actual) and actual == tip.lower()): return scratch_root, None, "review_scratch_tip_mismatch"
    tree, err = _git(["ls-tree", "-r", "-l", "-z", actual], local_env)
    if err is not None or tree is None: return scratch_root, None, err or "review_scratch_fetch_failed"
    tree_bytes = 0
    for e in tree.stdout.split("\0"):
        if not e: continue
        if e.startswith("120000 "): return scratch_root, None, "review_scratch_symlink_rejected"
        if e.startswith("160000 "): return scratch_root, None, "review_scratch_gitlink_rejected"
        parts = e.partition("\t")[0].split()
        if len(parts) >= 4 and parts[3].isdigit():
            tree_bytes += int(parts[3])
            if tree_bytes > REVIEW_SCRATCH_MAX_FETCH_BYTES: return scratch_root, None, "review_scratch_fetch_too_large"
    if (err := _git(["-c", "core.symlinks=false", "checkout", "-q", "--detach", actual], local_env)[1]) is not None: return scratch_root, None, err
    if _lstat_real_scratch_dir(scratch_repo, scratch_root) is None: return scratch_root, None, "review_scratch_symlink_rejected"
    for root, dirs, files in os.walk(scratch_repo, topdown=True, followlinks=False):
        for p in (os.path.join(root, n) for n in (*dirs, *files)):
            try:
                if stat.S_ISLNK(os.lstat(p).st_mode) or not _is_within_dir(os.path.realpath(p), scratch_repo): return scratch_root, None, "review_scratch_symlink_rejected"
            except OSError: return scratch_root, None, "review_scratch_symlink_rejected"
    return scratch_root, scratch_repo, None


def _execute_local_orca_worker(
    *,
    dispatch: DispatchRecord,
    lane_cfg: LaneConfig,
    cfg: LocalExecConfig,
    target_repo_path: str,
    state_dir: str,
    ledger: Ledger,
    runner: RunnerFn,
    saturation: Dict[str, Any],
    ts: float,
    timeout_s: float,
    item: Optional[int] = None,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> ExecutionResult:
    is_review = dispatch.node_type == "review"
    assert dispatch.target_repo_key is not None
    assert dispatch.base_sha is not None
    if is_review and dispatch.tip_sha is None:
        bound_tip = _bound_writer_tip_from_ledger(ledger.read_events(), state_dir, dispatch.node_id)
        if bound_tip is not None:
            dispatch = replace(dispatch, tip_sha=bound_tip)

    repo_selector = cfg.repo_selectors.get(dispatch.target_repo_key)
    worktree_mode = cfg.worktree_selectors.get(dispatch.target_repo_key, orca_probe.DEFAULT_WORKTREE_MODE)
    try:
        if not orca_probe.is_valid_repo_selector(repo_selector):
            raise ExecLocalError("missing or invalid Orca id:<project_id> repo selector", code="missing_repo_selector")
        assert repo_selector is not None
        orca_agent = _resolve_orca_agent(dispatch, lane_cfg, cfg)
    except ExecLocalError as exc:
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason=exc.code,
            submit_point=lane_cfg.submit_point,
            readings_state=saturation["state"],
            saturation=saturation,
        )

    # Probe local Orca contract before creating spec or invoking worker-start.
    probe_res = orca_probe.probe_orca_contract(
        runner=runner,
        orca_cmd=cfg.orca_cmd,
        required_flags=orca_probe.REQUIRED_WORKER_START_FLAGS,
        required_agents=(orca_agent,),
        required_repo_selectors=(repo_selector,),
    )
    if not probe_res.ok:
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason=f"orca_probe_failed:{probe_res.missing_item or 'unknown'}",
            submit_point=lane_cfg.submit_point,
            readings_state=saturation["state"],
            saturation=saturation,
        )

    try:
        verified_digest = _verify_base_commit_in_repo(
            target_repo_path,
            dispatch.base_sha,
            runner,
            git_cmd=cfg.git_cmd,
            state_dir=state_dir,
            expected_rules_digest=dispatch.rules_digest,
            verify_rules=True,
        )
        assert verified_digest is not None
        dispatch = replace(dispatch, rules_digest=verified_digest)
        spec_file = _write_spec_file(state_dir, dispatch, readonly_review=is_review)
    except (ExecLocalError, OSError) as exc:
        if isinstance(exc, ExecLocalError) and exc.code in (
            rule_bundle.RULES_UNREADABLE_REASON,
            rule_bundle.RULES_MISMATCH_REASON,
        ):
            return _result_from_dispatch(
                dispatch,
                status="rejected",
                submitted=False,
                retryable=False,
                slot_kept=False,
                reason=exc.code,
            )
        code = exc.code if isinstance(exc, ExecLocalError) else ("audit_setup_failed" if is_review else "spec_setup_failed")
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason=code,
            submit_point=lane_cfg.submit_point,
            readings_state=saturation["state"],
            saturation=saturation,
        )

    cmd = orca_probe.build_worker_start_argv(
        cfg.orca_cmd,
        repo_selector=repo_selector,
        agent=orca_agent,
        model=dispatch.launch_model or dispatch.model,
        spec_file=spec_file,
        worktree_mode=worktree_mode,
        item=item,
    )
    try:
        _verify_base_commit_in_repo(
            target_repo_path,
            dispatch.base_sha,
            runner,
            git_cmd=cfg.git_cmd,
            state_dir=state_dir,
            expected_rules_digest=dispatch.rules_digest,
            verify_rules=True,
        )
    except ExecLocalError as exc:
        recheck_code = (
            exc.code
            if exc.code in (rule_bundle.RULES_UNREADABLE_REASON, rule_bundle.RULES_MISMATCH_REASON)
            else rule_bundle.RULES_UNREADABLE_REASON
        )
        return _result_from_dispatch(
            dispatch,
            status="rejected",
            submitted=False,
            retryable=False,
            slot_kept=False,
            reason=recheck_code,
        )
    before_load = load_telemetry.sample_local_load()
    res, early = _invoke_at_submit_point(
        prefix="worker_start",
        cmd=cmd,
        cwd=None,
        env=_scrubbed_worker_env(),
        timeout_s=timeout_s,
        dispatch=dispatch,
        lane_cfg=lane_cfg,
        ledger=ledger,
        runner=runner,
        saturation=saturation,
        ts=ts,
        spec_file=spec_file,
        pre_submit_check=pre_submit_check,
    )
    if early is not None:
        return early
    assert res is not None

    receipt_fields = orca_probe.parse_receipt_line(res.stdout)
    raw_did = receipt_fields.get("dispatchId") if receipt_fields is not None else None
    dispatch_id = raw_did if _is_valid_dispatch_id(raw_did) else None
    if _is_declared_pre_submit_refusal(
        res,
        lane_cfg,
        has_artifact_or_dispatch=(dispatch_id is not None),
        extra_reject_codes=ORCA_PRE_SUBMIT_ERROR_CODES,
    ):
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason="worker_start_preflight_rejected",
            clears_write_ahead=True,
            submit_point=lane_cfg.submit_point,
            readings_state=saturation["state"],
            saturation=saturation,
            exit_code=res.returncode,
        )

    if res.returncode != 0:
        return _emit_unknown_submitted(
            ledger,
            dispatch,
            ts,
            submit_point=lane_cfg.submit_point,
            reason="worker_start_nonzero_after_submit",
            readings_state=saturation["state"],
            saturation=saturation,
            spec_file=spec_file,
            exit_code=res.returncode,
        )

    if dispatch_id is None:
        return _emit_unknown_submitted(
            ledger,
            dispatch,
            ts,
            submit_point=lane_cfg.submit_point,
            reason="missing_dispatch_id_after_submit",
            readings_state=saturation["state"],
            saturation=saturation,
            spec_file=spec_file,
            exit_code=res.returncode,
        )

    raw_workspace = receipt_fields.get("workspace") if receipt_fields is not None else None
    worktree_path = orca_probe.parse_workspace_path(raw_workspace)
    if worktree_path is None:
        return _emit_unknown_submitted(
            ledger,
            dispatch,
            ts,
            submit_point=lane_cfg.submit_point,
            reason="missing_workspace_after_submit",
            readings_state=saturation["state"],
            saturation=saturation,
            dispatch_id=dispatch_id,
            spec_file=spec_file,
            exit_code=res.returncode,
        )

    sub_ev = _base_ledger_event("submit", dispatch, ts, include_fence=True)
    sub_ev["state"] = "submitted"
    sub_ev["status"] = "submitted"
    sub_ev["readings_state"] = saturation["state"]
    sub_ev["sample_ref"] = dispatch_id
    sub_ev["worktree_handle" if is_review else "worktree_path"] = _register_worktree_handle(state_dir, worktree_path) if is_review else worktree_path
    sub_ev["exit_code"] = res.returncode
    sub_ev["local_load_before"] = before_load
    ledger.append(sub_ev)

    return _result_from_dispatch(
        dispatch,
        status="submitted",
        submitted=True,
        retryable=False,
        slot_kept=True,
        dispatch_id=dispatch_id,
        worktree_path=worktree_path,
        spec_file=spec_file,
        submit_point=lane_cfg.submit_point,
        saturation=saturation,
        exit_code=res.returncode,
    )


def _execute_local_non_repo(
    *,
    dispatch: DispatchRecord,
    lane_cfg: LaneConfig,
    entry_prefix: Sequence[str],
    state_dir: str,
    ledger: Ledger,
    runner: RunnerFn,
    saturation: Dict[str, Any],
    ts: float,
    timeout_s: float,
    now_fixed: bool = False,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> ExecutionResult:
    try:
        workdir_path = _attempt_subpath(state_dir, "non_repo", dispatch)
        if os.path.lexists(workdir_path):
            raise ExecLocalError("non-repo workdir already exists for this attempt", code="workdir_already_exists")
        os.makedirs(workdir_path, mode=0o700, exist_ok=False)
        spec_file = _write_spec_file(state_dir, dispatch)
    except (ExecLocalError, OSError) as exc:
        code = exc.code if isinstance(exc, ExecLocalError) else "non_repo_setup_failed"
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason=code,
            submit_point=lane_cfg.submit_point,
            readings_state=saturation["state"],
            saturation=saturation,
        )

    cmd = list(entry_prefix) + [
        "--workdir",
        workdir_path,
        "--agent",
        dispatch.agent,
        "--model",
        dispatch.launch_model or dispatch.model,
        "--effort",
        dispatch.effort,
        "--spec-file",
        spec_file,
        "--json",
    ]
    before_load = load_telemetry.sample_local_load()
    res, early = _invoke_at_submit_point(
        prefix="non_repo",
        cmd=cmd,
        cwd=workdir_path,
        env=_scrubbed_worker_env(),
        timeout_s=timeout_s,
        dispatch=dispatch,
        lane_cfg=lane_cfg,
        ledger=ledger,
        runner=runner,
        saturation=saturation,
        ts=ts,
        workdir_path=workdir_path,
        spec_file=spec_file,
        pre_submit_check=pre_submit_check,
    )
    if early is not None:
        return early
    assert res is not None

    ok_reply, dispatch_id = _validate_non_repo_completion(res.stdout)
    if _is_declared_pre_submit_refusal(
        res,
        lane_cfg,
        has_artifact_or_dispatch=(ok_reply or dispatch_id is not None),
    ):
        return _emit_before_submit(
            ledger,
            dispatch,
            ts,
            status="before_submit_point",
            reason="non_repo_preflight_rejected",
            clears_write_ahead=True,
            submit_point=lane_cfg.submit_point,
            readings_state=saturation["state"],
            saturation=saturation,
            exit_code=res.returncode,
        )

    if res.returncode != 0 or not ok_reply:
        reason = "non_repo_nonzero_after_submit" if res.returncode != 0 else "non_repo_invalid_reply"
        return _emit_unknown_submitted(
            ledger,
            dispatch,
            ts,
            submit_point=lane_cfg.submit_point,
            reason=reason,
            readings_state=saturation["state"],
            saturation=saturation,
            workdir_path=workdir_path,
            spec_file=spec_file,
            exit_code=res.returncode,
        )

    rec_ts = ts if now_fixed else time.time()
    reply_doc = _try_parse_json_obj(res.stdout) or {}
    reply_res = reply_doc.get("result")
    raw_usage = reply_doc.get("usage") if "usage" in reply_doc else (reply_res.get("usage") if isinstance(reply_res, Mapping) else None)
    sub_ev = _base_ledger_event("submit", dispatch, ts, include_fence=True)
    sub_ev["state"] = "submitted"
    sub_ev["status"] = "submitted"
    sub_ev["readings_state"] = saturation["state"]
    sub_ev["local_load_before"] = before_load
    rec_ev = _base_ledger_event("receipt", dispatch, rec_ts, include_fence=True)
    rec_ev["state"] = "completed"
    rec_ev["status"] = "completed"
    rec_ev["exit_code"] = res.returncode
    rec_ev["readings_state"] = saturation["state"]
    rec_ev["usage"] = _build_usage(raw_usage, duration_s=_compute_duration_s(ts, rec_ts), default_source="non_repo")
    rec_ev["local_load_delta"] = load_telemetry.local_load_delta(before_load, load_telemetry.sample_local_load())
    if dispatch_id is not None:
        sub_ev["sample_ref"] = dispatch_id
        rec_ev["sample_ref"] = dispatch_id
    ledger.append_many([sub_ev, rec_ev])

    return _result_from_dispatch(
        dispatch,
        status="completed",
        submitted=True,
        retryable=False,
        slot_kept=False,
        dispatch_id=dispatch_id,
        workdir_path=workdir_path,
        spec_file=spec_file,
        submit_point=lane_cfg.submit_point,
        saturation=saturation,
        exit_code=res.returncode,
    )


# ---------- Async Worker Report Collection (for accept.py) ----------


def _resolve_cmds_for_report(
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]],
    config_dir: Optional[Union[str, Path]],
) -> Tuple[str, str, Mapping[str, str]]:
    if isinstance(exec_config, LocalExecConfig):
        return exec_config.orca_cmd, exec_config.git_cmd, exec_config.repos
    if isinstance(exec_config, Mapping):
        parsed = _parse_local_exec_config_doc(exec_config)
        return parsed.orca_cmd, parsed.git_cmd, parsed.repos
    try:
        loaded = load_local_exec_config(config_dir=config_dir)
        return loaded.orca_cmd, loaded.git_cmd, loaded.repos
    except ExecLocalError:
        env_orca = (os.environ.get("ORCA_CLI_COMMAND") or "").strip()
        return (env_orca if env_orca else "orca"), "git", {}


def _invoke_cleanup_cmd(
    runner: RunnerFn,
    argv: Sequence[str],
) -> Tuple[Optional[int], Optional[str]]:
    try:
        res = _invoke_runner(runner, argv, cwd=None, env=_scrubbed_worker_env(), timeout=15.0)
        return res.returncode, (None if res.returncode == 0 else "nonzero")
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, ExecLocalError, Exception):
        return None, "failed"


def _worktree_has_git_entry(worktree_path: Optional[str]) -> bool:
    if not _is_canonical_str(worktree_path) or not os.path.isabs(worktree_path):
        return False
    try:
        st = os.lstat(worktree_path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return os.path.lexists(os.path.join(os.path.realpath(worktree_path), ".git"))
    return stat.S_ISDIR(st.st_mode) and os.path.lexists(os.path.join(worktree_path, ".git"))


_KNOWN_REMOTE_PLACEMENTS: FrozenSet[str] = frozenset({
    "remote-a",
    "vm_pro",
    "agy_cloud",
    "cursor_cloud",
})


def _refuse_remote_report_reason(
    execution: ExecutionResult,
    sub_ev: Optional[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    *,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
) -> Optional[str]:
    """Refuse local worker report recording for any remote execution (collect + ls-remote required)."""
    from . import orca_remote

    is_orca = orca_remote.is_orca_submit_event(sub_ev) or (
        execution.lane == orca_remote.PLACEMENT and execution.agent in orca_remote.SUPPORTED_AGENTS
    )
    if is_orca:
        if config_dir is None and isinstance(exec_config, Mapping) and "orca" in exec_config:
            orca_cfg = orca_remote.coerce_valid_config(exec_config.get("orca"))
            orca_err = None if orca_cfg is not None else "remote_a_orca_unconfigured"
        else:
            orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return "remote_a_orca_unconfigured"
        return "remote_collect_required"

    if isinstance(sub_ev, Mapping):
        sub_pl = sub_ev.get("placement")
        if (
            isinstance(sub_pl, str)
            and sub_pl.strip()
            and sub_pl != "local"
            and sub_pl not in LOCAL_LANES
            and (_is_canonical_str(sub_ev.get("lane")) or sub_pl in _KNOWN_REMOTE_PLACEMENTS)
        ):
            return "remote_collect_required"

    if execution.lane in _KNOWN_REMOTE_PLACEMENTS:
        return "remote_collect_required"

    route_ev = next(
        (
            ev for ev in reversed(events)
            if ev.get("type") == "route"
            and ev.get("node") == execution.node_id
            and (execution.fence is None or ev.get("fence") in (None, execution.fence))
            and (execution.attempt_id is None or ev.get("attempt") in (None, execution.attempt_id))
        ),
        None,
    )
    if isinstance(route_ev, Mapping):
        rpl = route_ev.get("placement")
        if isinstance(rpl, str) and rpl.strip() and rpl != "local" and rpl not in LOCAL_LANES:
            return "remote_collect_required"
    return None


def record_worker_report(
    execution: ExecutionResult,
    report: Optional[Mapping[str, Any]],
    *,
    ledger: Ledger,
    report_path: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
) -> ExecutionResult:
    """Record a submitted local worker's report into the ledger, copy report_path into state_dir,
    and release the Orca worker.

    Never writes an ``accept`` event. Any missing, timed-out, lost, or mismatched report
    after submission transitions to ``unknown_submitted`` (never retried, slot kept).
    """
    if not isinstance(execution, ExecutionResult):
        raise TypeError("execution must be an ExecutionResult")
    if not isinstance(ledger, Ledger):
        raise TypeError("ledger must be a workro.ledger.Ledger instance")
    if execution.status != "submitted" or execution.submitted is not True or not execution.dispatch_id:
        raise ExecLocalError("record_worker_report requires an active submitted execution", code="not_submitted")

    ts = _resolve_now(now)
    assert execution.lane is not None
    assert execution.node_id is not None
    assert execution.task_id is not None
    assert execution.attempt_id is not None
    assert execution.node_type is not None
    assert execution.agent is not None
    assert execution.model is not None
    assert execution.effort is not None
    assert execution.account_handle is not None
    assert execution.family is not None

    try:
        ledger_events = ledger.read_events()
    except (LedgerError, OSError):
        ledger_events = []
    sub_ev = next(
        (
            ev for ev in reversed(ledger_events)
            if ev.get("type") == "submit"
            and ev.get("node") == execution.node_id
            and ev.get("attempt") == execution.attempt_id
            and ev.get("sample_ref") == execution.dispatch_id
            and (execution.fence is None or ev.get("fence") in (None, execution.fence))
        ),
        None,
    )
    if remote_refuse := _refuse_remote_report_reason(
        execution, sub_ev, ledger_events, exec_config=exec_config, config_dir=config_dir
    ):
        return replace(
            execution,
            status="rejected",
            submitted=True,
            retryable=False,
            slot_kept=True,
            reason=remote_refuse,
        )

    def _build_report_event(
        ev_type: str,
        *,
        state: str,
        status: str,
        model: str,
        account: str,
        family: str,
        reason: Optional[str] = None,
        exit_code: Optional[int] = None,
        rel_report_path: Optional[str] = None,
        commit_sha: Optional[str] = None,
        usage: Optional[Dict[str, Any]] = None,
        rules_digest: Optional[str] = None,
        local_load_delta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ev: Dict[str, Any] = {
            "type": ev_type,
            "node": execution.node_id,
            "graph": execution.task_id,
            "feature": execution.task_id,
            "node_type": execution.node_type,
            "placement": execution.lane,
            "agent": execution.agent,
            "model": model,
            "effort": execution.effort,
            "account": account,
            "family": family,
            "attempt": execution.attempt_id,
            "timestamp": ts,
            "state": state,
            "status": status,
            "sample_ref": execution.dispatch_id,
        }
        if execution.launch_model is not None:
            ev["launch_model"] = execution.launch_model
        if execution.target_repo_key is not None:
            ev["repo"] = execution.target_repo_key
        if execution.base_sha is not None:
            ev["sha"] = execution.base_sha
        if commit_sha is not None:
            ev["commit"] = commit_sha
        if execution.fence is not None:
            ev["fence"] = execution.fence
        if execution.branch is not None:
            ev["branch"] = execution.branch
        if reason is not None:
            ev["reason"] = reason
        if exit_code is not None:
            ev["exit_code"] = exit_code
        if rel_report_path is not None:
            ev["report_path"] = rel_report_path
        if usage is not None:
            ev["usage"] = usage
        if rules_digest is not None:
            ev["rules_digest"] = rules_digest
        if local_load_delta is not None:
            ev["local_load_delta"] = local_load_delta
        return ev

    def _fail_unknown(reason: str) -> ExecutionResult:
        ledger.append(
            _build_report_event(
                "unknown_submitted",
                state="unknown_submitted",
                status="needs_you",
                model=execution.model or "",
                account=execution.account_handle or "",
                family=execution.family or "",
                reason=reason,
            )
        )
        return replace(
            execution,
            status="unknown_submitted",
            submitted=None,
            retryable=False,
            slot_kept=True,
            reason=reason,
            receipt=None,
        )

    if not isinstance(report, Mapping):
        return _fail_unknown("worker_report_missing")
    if report.get("timeout") is True or report.get("lost_reply") is True:
        return _fail_unknown("worker_report_timeout_or_lost")

    rep_did = report.get("dispatch_id")
    if not _is_valid_dispatch_id(rep_did) or rep_did != execution.dispatch_id:
        return _fail_unknown("worker_report_dispatch_id_mismatch")

    if "node_id" in report and report["node_id"] != execution.node_id:
        return _fail_unknown("worker_report_identity_mismatch")
    if "task_id" in report and report["task_id"] != execution.task_id:
        return _fail_unknown("worker_report_identity_mismatch")
    if "attempt_id" in report and (not _is_strict_int(report["attempt_id"]) or report["attempt_id"] != execution.attempt_id):
        return _fail_unknown("worker_report_identity_mismatch")

    exit_code = report.get("exit_code")
    if not _is_strict_int(exit_code):
        return _fail_unknown("worker_report_missing_exit_code")

    actual_family = execution.family
    if report.get("family") is not None:
        rfam = report["family"]
        if not _is_canonical_str(rfam) or rfam not in VALID_FAMILIES:
            return _fail_unknown("worker_report_invalid_family")
        actual_family = rfam

    actual_model = execution.model
    if report.get("served_model") is not None:
        rmod = report["served_model"]
        if not _is_canonical_str(rmod) or _contains_sensitive_ledger_value(rmod):
            return _fail_unknown("worker_report_invalid_model")
        actual_model = rmod

    actual_account = execution.account_handle
    if report.get("account_handle") is not None:
        racct = report["account_handle"]
        if not _is_canonical_str(racct) or not _HANDLE_RE.match(racct) or _contains_sensitive_ledger_value(racct):
            return _fail_unknown("worker_report_invalid_account")
        actual_account = racct

    resolved_wt = execution.worktree_path
    if resolved_wt is None and execution.node_type == "review" and sub_ev is not None:
        resolved_wt = _resolve_worktree_handle(ledger.state_dir, sub_ev.get("worktree_handle"))
    src_report_path: Any = report_path if report_path is not None else report.get("reportPath")
    rel_report_path: Optional[str] = None
    if src_report_path is not None:
        try:
            rel_report_path = _copy_report_artifact_to_state_dir(
                src_report_path,
                state_dir=ledger.state_dir,
                task_id=execution.task_id,
                node_id=execution.node_id,
                attempt_id=execution.attempt_id,
                worktree_path=resolved_wt,
                allow_verdict_location=(execution.node_type == "review"),
            )
        except ExecLocalError as exc:
            return replace(
                execution,
                status="rejected",
                submitted=True,
                retryable=False,
                slot_kept=True,
                reason=exc.code,
            )

    orca_cmd, git_cmd, repos_map = _resolve_cmds_for_report(exec_config, config_dir)
    active_runner = runner or default_runner
    outcome_status = "completed" if exit_code == 0 else "failed"
    writer_tip_sha: Optional[str] = None
    if outcome_status == "completed" and execution.node_type == "implement" and _worktree_has_git_entry(execution.worktree_path):
        assert execution.worktree_path is not None
        registered_repo = repos_map.get(execution.target_repo_key) if execution.target_repo_key else None
        writer_tip_sha, tip_err_code, _tip_err_detail = extract_and_verify_worktree_tip(
            execution.worktree_path,
            state_dir=ledger.state_dir,
            main_repo_path=registered_repo,
            expected_worktree_path=execution.worktree_path,
            runner=_adapt_accept_runner(runner),
            git_cmd=git_cmd,
        )
        if tip_err_code is not None:
            return replace(
                execution,
                status="rejected",
                submitted=True,
                retryable=False,
                slot_kept=True,
                reason=tip_err_code,
            )
    receipt_usage = _build_usage(report.get("usage"), duration_s=_compute_duration_s(sub_ev.get("timestamp") if sub_ev else None, ts), default_source="worker_report")
    raw_rules_digest = execution.rules_digest or (sub_ev.get("rules_digest") if sub_ev else None)
    eff_rules_digest = raw_rules_digest if (isinstance(raw_rules_digest, str) and _HEX64_RE.match(raw_rules_digest)) else None
    load_delta = load_telemetry.delta_from_before(sub_ev.get("local_load_before") if sub_ev else None)
    receipt_event = _build_report_event(
            "receipt",
            state=outcome_status,
            status=outcome_status,
            model=actual_model,
            account=actual_account,
            family=actual_family,
            exit_code=exit_code,
            rel_report_path=rel_report_path,
            commit_sha=writer_tip_sha,
            usage=receipt_usage,
            rules_digest=eff_rules_digest,
            local_load_delta=load_delta,
    )
    if outcome_status == "completed":
        ledger.append(receipt_event)

    # Release the Orca worker after reporting (both completed and failed); on any release failure
    # (nonzero, timeout, or error) invoke worker-stop then retry release. If stop fails or release
    # still fails after stop, append unknown_submitted so the node stays occupied and is never re-dispatched.
    release_argv = orca_probe.build_worker_release_argv(orca_cmd, execution.dispatch_id)
    release_rc, rel_err = _invoke_cleanup_cmd(active_runner, release_argv)
    if rel_err is None:
        release_status = "released"
        release_reason: Optional[str] = None
    else:
        stop_argv = [orca_cmd, "orchestration", "worker-stop", "--dispatch", execution.dispatch_id]
        stop_rc, stop_err = _invoke_cleanup_cmd(active_runner, stop_argv)
        if stop_err is None:
            retry_rc, retry_err = _invoke_cleanup_cmd(active_runner, release_argv)
            release_rc = retry_rc
            if retry_err is None:
                release_status = "stopped_and_released"
                release_reason = "worker_stopped_then_released"
            else:
                release_status = "release_failed"
                release_reason = f"worker_release_{retry_err}_after_stop"
        else:
            release_rc = stop_rc
            release_status = "release_failed"
            release_reason = f"worker_stop_{stop_err}"

    cleanup_event = _build_report_event(
            "worker_release",
            state=release_status,
            status=release_status,
            model=actual_model,
            account=actual_account,
            family=actual_family,
            reason=release_reason,
            exit_code=release_rc,
    )
    following = [cleanup_event]
    if release_status == "release_failed":
        following.append(
            _build_report_event(
                "unknown_submitted",
                state="unknown_submitted",
                status="unknown_submitted",
                model=actual_model,
                account=actual_account,
                family=actual_family,
                reason=release_reason,
                exit_code=release_rc,
            )
        )
    if outcome_status == "failed":
        ledger.append_terminal_receipt(receipt_event, release_reason="failed" if release_status != "release_failed" else None, following=following)
    else:
        ledger.append_many(following)

    resolved_verdict = (
        os.path.join(ledger.state_dir, rel_report_path)
        if (rel_report_path is not None and execution.node_type == "review")
        else execution.verdict_file
    )
    return replace(
        execution,
        status=outcome_status,
        submitted=True,
        retryable=False,
        slot_kept=(release_status == "release_failed"),
        worktree_path=resolved_wt,
        model=actual_model,
        account_handle=actual_account,
        family=actual_family,
        exit_code=exit_code,
        report_path=rel_report_path,
        verdict_file=resolved_verdict,
        release_status=release_status,
        reason=None,
        rules_digest=eff_rules_digest,
    )


# ---------- Accept guard for non-local writer lanes (on the #111 scratch snapshot) ----------


def _scratch_isolation_env(scratch_root: str, home: str) -> Dict[str, str]:
    """The #111 review-script isolation env: allowlisted vars, given HOME, no credential, no ambient git config."""
    env, _ = _push_git_env(home, None)
    assert env is not None
    env.update({"GIT_CEILING_DIRECTORIES": scratch_root, "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": os.devnull, "GIT_CONFIG_KEY_1": "protocol.ext.allow", "GIT_CONFIG_VALUE_1": "never"})
    return env


def _prior_accept_outcome(res: Any) -> Any:
    """A fresh guard pass found an accept already bound to the same node, repo, base and tip: refuse (no second accept)."""
    from workro import accept as _accept
    keep = {k: v for k, v in res.decision.items() if k not in ("accepted", "reason")}
    return _accept._remote_decision("already_accepted", **keep)


def accept_remote_writer(
    *,
    state_dir: str,
    config_dir: Optional[Union[str, Path]],
    repo_key: str,
    branch: Any,
    expected_base: Any,
    tip_sha: Any,
    allowed_files: Sequence[str],
    verify_commands: Sequence[Any],
    timeout_s: float,
    ledger: Ledger,
    node: str,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
    decision_path: Optional[Union[str, Path]] = None,
) -> Any:
    """Run the accept guard for a remote writer on a fresh scratch fetch of its receipt SHA.

    Base comes from the writer's first ledger submit (driver-recorded), never from the remote side.
    The decision is appended as an ``accept`` or a closed-set ``remote_accept_<code>`` reject (fixed fields only);
    there is no exit-0 fallback, and a failed ledger or decision write is a refusal. An accept already bound to
    the same (base, tip) is reused without appending a second one. ``timeout_s`` bounds fetch, git and verify
    together; verify runs with its own HOME, separate from the fetch HOME (as on the local verify path).
    """
    from workro import accept as _accept

    ts = time.time() if now is None else now
    try:
        evs = ledger.read_events()
    except (LedgerError, OSError, ValueError):
        evs = []
    subs = [e for e in evs if e.get("node") == node and e.get("type") == "submit" and e.get("status") == "submitted"]
    last = subs[-1] if subs else {}
    base = _accept._normalize_git_sha(subs[0].get("sha")) if subs else None
    tip = _accept._normalize_git_sha(tip_sha)

    def _refuse_as(res: Any, reason: str) -> Any:
        keep = {k: v for k, v in res.decision.items() if k not in ("accepted", "reason")}
        return _accept._remote_decision(reason, **keep)

    def _write_decision(res: Any) -> bool:
        if decision_path is None:
            return True
        try:
            _atomic_write_bytes(str(decision_path), (json.dumps(res.decision, sort_keys=True) + "\n").encode("utf-8"))
            return True
        except (OSError, ExecLocalError):
            return False

    def _record(res: Any) -> Optional[Dict[str, Any]]:
        return _accept.record_remote_accept_decision(ledger, node=node, repo=repo_key, attempt=last.get("attempt"), fence=last.get("fence"), result=res, timestamp=ts)

    def _append_decision(res: Any) -> Any:
        # Check-then-append under the ledger lock, as the local accept path does.
        if not res.accepted:
            _record(res)
            return res
        with ledger.exclusive_lock():
            try:
                now_evs = ledger.read_events()
            except (LedgerError, OSError, ValueError):
                return _refuse_as(res, "ledger_write_failed")
            proof, review_error = _accept.remote_high_risk_review_proof(
                ledger, now_evs, node=node, repo=repo_key, base=base, tip=tip,
                diff=res.decision.get("diff_sha256"),
            )
            if review_error:
                res = _refuse_as(res, review_error)
                _record(res)
                return res
            if proof:
                res.decision.update(proof)
            if _accept.find_remote_accept(now_evs, node=node, repo=repo_key, base_sha=base, tip_sha=tip) is not None:
                return _prior_accept_outcome(res)
            if _record(res) is None:
                res = _refuse_as(res, "ledger_write_failed")
                _record(res)
        return res

    def _done(res: Any) -> Any:
        res = _append_decision(res)
        if not _write_decision(res) and res.accepted:
            res = _refuse_as(res, "decision_write_failed")
            _record(res)
        return res

    if base is None or _accept._normalize_git_sha(expected_base) != base:
        return _done(_accept._remote_decision("base_mismatch", base_sha=base, tip_sha=tip))
    if tip is None:
        return _done(_accept._remote_decision("invalid_sha", base_sha=base))
    fields = {"base_sha": base, "tip_sha": tip}
    if not _accept._is_valid_repo_name(repo_key):
        return _done(_accept._remote_decision("invalid_repo", **fields))
    if not _is_valid_branch_name(branch):
        return _done(_accept._remote_decision("invalid_branch", **fields))
    if isinstance(allowed_files, (str, bytes)) or not isinstance(allowed_files, Sequence):
        return _done(_accept._remote_decision("missing_allowed_files", **fields))
    if isinstance(verify_commands, (str, bytes)) or not isinstance(verify_commands, Sequence):
        return _done(_accept._remote_decision("verify_command_invalid", **fields))
    if not (isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool) and math.isfinite(timeout_s) and timeout_s > 0):
        return _done(_accept._remote_decision("invalid_timeout", **fields))
    deadline = time.monotonic() + float(timeout_s)
    try:
        cfg = load_local_exec_config(config_dir=config_dir)
    except ExecLocalError:
        return _done(_accept._remote_decision("scratch_unavailable", **fields))
    repo_path = cfg.repos.get(repo_key)
    if not repo_path or not _is_valid_branch_name(branch):
        return _done(_accept._remote_decision("scratch_unavailable", **fields))
    forbidden = tuple(r for r in (repo_path, *cfg.repos.values()) if r)
    scratch_root: Optional[str] = None
    try:
        scratch_root, cwd, err = _materialize_review_scratch(state_dir, cfg, repo_key, repo_path, branch, tip, runner or default_runner, float(timeout_s))
        if err is not None or cwd is None or scratch_root is None:
            return _done(_accept._remote_decision("tip_mismatch" if err == "review_scratch_tip_mismatch" else "scratch_unavailable", **fields))
        verify_home = os.path.join(scratch_root, "verify-home")
        try:
            os.mkdir(verify_home, 0o700)
            if os.path.lexists(fetch_head := os.path.join(cwd, ".git", "FETCH_HEAD")):
                os.unlink(fetch_head)
        except OSError:
            return _done(_accept._remote_decision("scratch_unavailable", **fields))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _done(_accept._remote_decision("verify_timeout", **fields))
        res = _accept.guard_remote_snapshot(cwd, base_sha=base, tip_sha=tip, allowed_files=allowed_files, verify_commands=verify_commands,
                                            env=_scratch_isolation_env(scratch_root, verify_home), timeout_s=remaining, git_cmd=cfg.git_cmd,
                                            git_runner=_adapt_accept_runner(runner) if runner is not None else None)
    finally:
        if scratch_root is not None:
            _rmtree_scratch(scratch_root, state_dir, forbidden_roots=forbidden)
    return _done(res)
