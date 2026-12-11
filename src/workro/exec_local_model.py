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
from workro.orca_probe import _is_strict_int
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

__all__ = [n for n in globals() if not n.startswith("__")]
