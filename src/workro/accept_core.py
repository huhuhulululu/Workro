"""Strict JSON, command runner, credential environment, and ledger event builders."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
from dataclasses import dataclass
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import struct
import subprocess
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse
from workro.ledger import ALLOWED_KEYS, Ledger, LedgerError, _SENSITIVE_PATTERNS as _LEDGER_SENSITIVE_PATTERNS, validate_event
from workro.model_lineage import _FAMILY_ALIASES, infer_family_from_model
from workro.readings import VALID_FAMILIES
from workro.redclass import VALID_RED_CLASSES, classify_failure
from workro.scheduler import FORBIDDEN_OWNED_FILES, GraphError, normalize_path, paths_overlap, validate_owned_entry

# Forbidden git configuration files that a worker may never modify, add, or delete.

FORBIDDEN_GIT_CONFIG_FILES = FORBIDDEN_OWNED_FILES

# Git object modes allowed in committed worker diffs / trees.

ALLOWED_GIT_FILE_MODES = frozenset({"000000", "100644", "100755"})

ALLOWED_TREE_BLOB_MODES = frozenset({"100644", "100755"})

GIT_SYMLINK_MODE = "120000"

GIT_GITLINK_MODE = "160000"

# Default branches that open_pr must never push directly.

PROTECTED_DEFAULT_BRANCHES = frozenset({"main", "master"})

# Verdict decision strings accepted as a passing review outcome.

PASSING_VERDICTS = frozenset({"approve", "approved", "pass", "passed", "go", "ok"})

# Valid ledger enums (kept in sync with workro.ledger without importing private symbols).

VALID_NODE_TYPES = frozenset({"implement", "review", "diagnose", "host_accept", "merge", "replay"})

VALID_RISK_LEVELS = frozenset({"small", "normal", "high"})

# Single-family agent harnesses used to cross-check receipt consistency (multi-family harnesses like agy omitted).

_SINGLE_FAMILY_AGENTS = {
    "claude": "anthropic",
    "codex": "openai",
    "gemini": "google",
    "grok": "xai",
}

# Allowlisted read-only command executables accepted for audit read evidence (never echo/printf/shells/awk).

ALLOWED_READ_EXECUTABLES = frozenset({"cat", "nl", "head", "tail", "grep", "rg", "diff", "cut"})

ALLOWED_GIT_READ_SUBCOMMANDS = frozenset({"diff", "show", "grep", "cat-file", "log"})

_FORBIDDEN_GIT_READ_FLAGS = frozenset({"--format", "--pretty", "--no-index", "--ext-diff", "--output"})

_SAFE_SED_RANGE_RE = re.compile(r"^\d+(?:,\d+)?p$")

# Exact key schemas per record (zero aliases, zero unknown keys).

VERDICT_EXACT_KEYS = frozenset({"repo", "base", "tip", "diff_sha256", "verdict"})

AUDIT_COMMAND_EXACT_KEYS = frozenset({"command", "exit_code", "stdout"})

MODEL_IDENTITY_EXACT_KEYS = frozenset({"requested", "served", "swapped"})

AUDIT_RECORD_EXACT_KEYS = frozenset(
    {"session", "node", "repo", "base", "tip", "diff_sha256", "commands", "model_identity"}
)

ACCEPTED_REVIEW_EXACT_KEYS = frozenset(
    {
        "node",
        "session",
        "repo",
        "base",
        "tip",
        "diff_sha256",
        "verdict_sha256",
        "verdict",
        "audit_sha256",
        "served_family",
        "served_model",
    }
)

WRITER_ACTUAL_EXACT_KEYS = frozenset({"family", "served_model"})

GH_PR_VIEW_EXACT_KEYS = frozenset(
    {
        "number",
        "url",
        "state",
        "headRefName",
        "headRefOid",
        "baseRefName",
        "isCrossRepository",
        "headRepository",
        "headRepositoryOwner",
    }
)

GH_HEAD_REPO_ALLOWED_KEYS = frozenset({"id", "name", "nameWithOwner"})

GH_HEAD_OWNER_ALLOWED_KEYS = frozenset({"id", "login", "name"})

# Allowlisted base environment variables passed to untrusted verify_commands subprocesses.

_SAFE_VERIFY_ENV_KEYS = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMPDIR",
        "PYTHONIOENCODING",
        "VIRTUAL_ENV",
    }
)

# Git environment variables stripped so ambient env cannot hijack git directory resolution.

_STRIPPED_GIT_ENV_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_EXTERNAL_DIFF",
        "GIT_CURL_VERBOSE", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE",
    }
)

_STRIPPED_GIT_ENV_PREFIXES = ("GIT_TRACE", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

_GIT_ISOLATION_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

_FORBIDDEN_PASSTHROUGH_ENV = frozenset({"HOME", "USERPROFILE", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "BASH_ENV", "ENV", "IFS", "PYTHONSTARTUP", "PYTHONPATH"})

_CRED_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*(?::[1-9][0-9]{0,4})?$")

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_CRED_ERROR_PATTERNS = (
    (re.compile(r"(://)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(?i)(\bauthorization\s*:\s*(?:bearer|basic|token)\s+|\bbearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\b(?:password|passwd|token|secret)\s*[=:]\s*['\"]?)[^\s\"']+"), r"\1[REDACTED]"),
)

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")

_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")

_SCP_PUSH_URL_RE = re.compile(r"^git@[A-Za-z0-9._-]+:[A-Za-z0-9._/-]+$")

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_BRANCH_BAD_RE = re.compile(r"[\x00-\x1f\x7f\s~^:?*\[\\]|\.\.|@\{|//")

_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

_SHELL_META_RE = re.compile(r"(?:&&|\|\||[;|`<>]|\$\(|[\r\n\x00])")

_PR_URL_PATH_RE = re.compile(r"^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?$")

_LINE_NUM_TAB_RE = re.compile(r"^\s*\d+\t(.*)$")

_GREP_LINE_PREFIX_RE = re.compile(r"^(?:[^:\s]+:)?\d+:(.*)$")

_GLOB_META_CHARS = frozenset({"*", "?", "["})

DEFAULT_CMD_TIMEOUT_S = 120.0

DEFAULT_VERIFY_TIMEOUT_S = 300.0

class _DuplicateJSONKeyError(ValueError):
    """Internal error raised when JSON contains duplicate object keys."""

@dataclass(frozen=True)

class CommandResult:
    """Normalized result returned by the injectable command runner."""

    returncode: int
    stdout: str = ""
    stderr: str = ""

RunnerFn = Callable[..., Any]

@dataclass(frozen=True)

class AuditCaptureResult:
    """Result of capturing a trusted local audit record into Workro's state store."""

    ok: bool
    reason: Optional[str] = None
    detail: Optional[str] = None
    node: Optional[str] = None
    session: Optional[str] = None
    audit_sha256: Optional[str] = None
    store_path: Optional[str] = None

@dataclass(frozen=True)

class IntakeResult:
    """Result of zero-trust worker worktree inspection (Plan §8.4)."""

    ok: bool
    reason: Optional[str] = None
    detail: Optional[str] = None
    base_sha: Optional[str] = None
    tip_sha: Optional[str] = None
    diff_sha256: Optional[str] = None
    changed_files: Tuple[str, ...] = ()
    verdict_file: Optional[str] = None
    readonly: bool = False
    violations: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "base_sha": self.base_sha,
            "tip_sha": self.tip_sha,
            "diff_sha256": self.diff_sha256,
            "changed_files": list(self.changed_files),
            "verdict_file": self.verdict_file,
            "readonly": self.readonly,
            "violations": list(self.violations),
        }

@dataclass(frozen=True)

class ReviewEvidenceResult:
    """Result of strict review verdict binding, read evidence, and model identity checks."""

    ok: bool
    reason: Optional[str] = None
    detail: Optional[str] = None
    stale: bool = False
    repo: Optional[str] = None
    base_sha: Optional[str] = None
    tip_sha: Optional[str] = None
    diff_sha256: Optional[str] = None
    review_node: Optional[str] = None
    session: Optional[str] = None
    served_family: Optional[str] = None
    served_model: Optional[str] = None
    matched_line: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "stale": self.stale,
            "repo": self.repo,
            "base_sha": self.base_sha,
            "tip_sha": self.tip_sha,
            "diff_sha256": self.diff_sha256,
            "review_node": self.review_node,
            "session": self.session,
            "served_family": self.served_family,
            "served_model": self.served_model,
            "matched_line": self.matched_line,
        }

@dataclass(frozen=True)

class VerifyResult:
    """Result of machine rerun of trusted policy verify_commands in a pinned detached checkout."""

    ok: bool
    reason: Optional[str] = None
    detail: Optional[str] = None
    red_class: Optional[str] = None
    failed_command: Optional[str] = None
    exit_code: Optional[int] = None
    commands_run: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "red_class": self.red_class,
            "failed_command": self.failed_command,
            "exit_code": self.exit_code,
            "commands_run": list(self.commands_run),
        }

@dataclass(frozen=True)

class AcceptResult:
    """End-to-end result of zero-trust acceptance with ledger recording."""

    ok: bool
    reason: Optional[str] = None
    detail: Optional[str] = None
    event_type: Optional[str] = None
    intake: Optional[IntakeResult] = None
    reviews: Tuple[ReviewEvidenceResult, ...] = ()
    verify: Optional[VerifyResult] = None
    ledger_event: Optional[Dict[str, Any]] = None
    rules_digest: Optional[str] = None

@dataclass(frozen=True)

class PushCredential:
    host: str
    helper: str
    env_passthrough: Tuple[str, ...] = ()
    env_values: Tuple[Tuple[str, str], ...] = ()

@dataclass(frozen=True)

class OpenPRResult:
    """Result of branch push and PR creation verified against ledger accept + strict server readings."""

    ok: bool
    reason: Optional[str] = None
    detail: Optional[str] = None
    branch: Optional[str] = None
    base_branch: Optional[str] = None
    tip_sha: Optional[str] = None
    pr_number: Optional[int] = None
    pr_url: Optional[str] = None
    ledger_event: Optional[Dict[str, Any]] = None

def _is_strict_int(val: Any) -> bool:
    """Return True iff val is an exact int (rejects bool and float such as 0.0)."""
    return type(val) is int

def _is_strict_bool(val: Any) -> bool:
    return type(val) is bool

def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())

def _no_dup_object_pairs_hook(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise _DuplicateJSONKeyError(f"duplicate JSON key: {k!r}")
        obj[k] = v
    return obj

def _reject_json_constant(val: str) -> Any:
    raise ValueError(f"non-standard JSON constant forbidden: {val!r}")

def _loads_json_strict(raw: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Decode JSON object rejecting duplicate keys at any depth and NaN/Infinity."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "empty JSON input"
    try:
        doc = json.loads(
            raw,
            object_pairs_hook=_no_dup_object_pairs_hook,
            parse_constant=_reject_json_constant,
        )
    except _DuplicateJSONKeyError as exc:
        return None, str(exc)
    except (ValueError, TypeError, RecursionError) as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(doc, dict):
        return None, "JSON root must be an object"
    return doc, None

def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")

def _canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()

def _check_exact_keys(
    obj: Any,
    expected_keys: frozenset,
    label: str,
) -> Optional[str]:
    if not isinstance(obj, Mapping):
        return f"{label} must be a mapping"
    actual = set(obj.keys())
    if not all(isinstance(k, str) for k in actual):
        return f"{label} contains non-string keys"
    missing = sorted(expected_keys - actual)
    extra = sorted(actual - expected_keys)
    if missing or extra:
        return f"{label} key mismatch (missing={missing}, extra={extra})"
    return None

def default_runner(
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> CommandResult:
    """Execute a subprocess command without a shell."""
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
    return CommandResult(
        returncode=int(proc.returncode),
        stdout=proc.stdout.decode("utf-8", "replace"),
        stderr=proc.stderr.decode("utf-8", "replace"),
    )

def _invoke_runner(
    runner: Optional[RunnerFn],
    argv: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = DEFAULT_CMD_TIMEOUT_S,
) -> Tuple[Optional[CommandResult], Optional[str]]:
    """Invoke the injectable runner and normalize its output; fail closed on errors."""
    fn = default_runner if runner is None else runner
    cmd_list = [str(x) for x in argv]
    try:
        raw = fn(cmd_list, cwd=cwd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "runner unavailable: command timed out"
    except OSError as exc:
        return None, f"runner unavailable: os error ({exc.__class__.__name__})"
    except Exception as exc:
        return None, f"runner unavailable: unexpected error ({exc.__class__.__name__})"

    if isinstance(raw, CommandResult):
        rc, out, err = raw.returncode, raw.stdout, raw.stderr
    elif isinstance(raw, tuple) and len(raw) == 3:
        rc, out, err = raw
    elif isinstance(raw, tuple) and len(raw) == 2:
        rc, out = raw
        err = ""
    else:
        return None, "runner returned malformed result"

    if not _is_strict_int(rc):
        return None, "runner returned non-integer returncode"
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    if not isinstance(out, str) or not isinstance(err, str):
        return None, "runner returned non-string output"
    return CommandResult(returncode=rc, stdout=out, stderr=err), None

def _redact_error_text(text: str) -> str:
    out = text
    for kind, pat in _LEDGER_SENSITIVE_PATTERNS:
        if kind.startswith("secret_"):
            out = pat.sub("[REDACTED]", out)
    for pat, repl in _CRED_ERROR_PATTERNS:
        out = pat.sub(repl, out)
    return out

def _clean_git_env(clean_home: Optional[str] = None) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_GIT_ENV_KEYS and not k.startswith(_STRIPPED_GIT_ENV_PREFIXES)}
    if clean_home is not None:
        env["HOME"] = clean_home
    env.update(_GIT_ISOLATION_ENV)
    return env

def _https_push_url_host(push_url: str) -> Optional[str]:
    if not isinstance(push_url, str) or not push_url.startswith("https://"):
        return None
    try:
        p = urlparse(push_url)
        return None if (not p.hostname or p.username or p.password) else (f"{p.hostname.lower()}:{p.port}" if p.port is not None else p.hostname.lower())
    except ValueError:
        return None

def _push_git_env(clean_home: str, cred: Optional[PushCredential]) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    extra = dict(_GIT_ISOLATION_ENV)
    if cred is not None:
        for k in cred.env_passthrough:
            if k in os.environ:
                val = os.environ[k]
                if not isinstance(val, str) or _has_control_chars(val):
                    return None, "passthrough environment variable contains control characters"
                extra[k] = val
        extra.update(cred.env_values)
    return _safe_verify_env(extra, clean_home), None

def _safe_verify_env(extra: Mapping[str, str], clean_home: str) -> Dict[str, str]:
    env: Dict[str, str] = {k: os.environ[k] for k in _SAFE_VERIFY_ENV_KEYS if k in os.environ}
    env["HOME"] = clean_home
    env.update(extra)
    return env

def _normalize_git_sha(val: Any) -> Optional[str]:
    if not isinstance(val, str) or not _GIT_SHA_RE.match(val.strip()):
        return None
    return val.strip().lower()

def _normalize_sha256(val: Any) -> Optional[str]:
    if not isinstance(val, str) or not _SHA256_RE.match(val.strip()):
        return None
    return val.strip().lower()

def _is_valid_repo_name(val: Any) -> bool:
    return isinstance(val, str) and bool(_REPO_NAME_RE.match(val.strip()))

def _is_valid_push_url(val: Any) -> bool:
    """Validate an explicit trusted git push URL (never a bare remote name or ext:: helper)."""
    if not isinstance(val, str) or not val or val != val.strip():
        return False
    if _has_control_chars(val) or any(ch.isspace() for ch in val) or val.startswith("-"):
        return False
    if "::" in val:
        return False
    if val.startswith(("https://", "ssh://")):
        try:
            parsed = urlparse(val)
            host = parsed.hostname
        except ValueError:
            return False
        return bool(host) and bool(parsed.path and parsed.path != "/")
    if val.startswith("file:///"):
        return len(val) > len("file:///") and ".." not in val.split("/")
    if val.startswith("git@"):
        return bool(_SCP_PUSH_URL_RE.match(val)) and ".." not in val.split("/")
    return False

def _is_valid_branch_name(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s or s != val:
        return False
    if s.startswith("-") or s.startswith("/") or s.endswith("/") or s.endswith(".") or s.endswith(".lock"):
        return False
    return not bool(_BRANCH_BAD_RE.search(s))

def _resolve_now_safe(now: Optional[float]) -> Tuple[Optional[float], Optional[str]]:
    if now is None:
        return time.time(), None
    if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now) or now < 0:
        return None, "now must be a finite non-negative number"
    return float(now), None

def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)

def _build_whitelisted_event(
    event_type: str,
    *,
    timestamp: float,
    node: Optional[str] = None,
    graph: Optional[str] = None,
    repo: Optional[str] = None,
    node_type: Optional[str] = None,
    risk: Optional[str] = None,
    feature: Optional[str] = None,
    sample_ref: Optional[str] = None,
    commit: Optional[str] = None,
    sha: Optional[str] = None,
    diff_sha256: Optional[str] = None,
    reason: Optional[str] = None,
    status: Optional[str] = None,
    exit_code: Optional[int] = None,
    pr_number: Optional[int] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
    family: Optional[str] = None,
    model: Optional[str] = None,
    rules_digest: Optional[str] = None,
    routing: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    ev: Dict[str, Any] = {"type": event_type, "timestamp": timestamp}
    str_fields = {
        "node": node,
        "graph": graph,
        "repo": repo,
        "node_type": node_type,
        "risk": risk,
        "feature": feature,
        "sample_ref": sample_ref,
        "commit": commit,
        "sha": sha,
        "diff_sha256": diff_sha256,
        "reason": reason,
        "status": status,
        "family": family,
        "model": model,
        "rules_digest": rules_digest,
    }
    for k, v in str_fields.items():
        if isinstance(v, str) and v.strip():
            ev[k] = v.strip()

    if _is_strict_int(exit_code):
        ev["exit_code"] = exit_code
    if _is_strict_int(pr_number) and pr_number >= 1:
        ev["pr_number"] = pr_number
    if _is_strict_int(attempt) and attempt >= 1:
        ev["attempt"] = attempt
    if _is_strict_int(fence) and fence >= 1:
        ev["fence"] = fence

    if isinstance(routing, Mapping):
        for rk in ("placement", "agent", "model", "effort", "account", "family"):
            if rk in ev:
                continue
            rv = routing.get(rk)
            if isinstance(rv, str) and rv.strip():
                ev[rk] = rv.strip()

    ev = {k: v for k, v in ev.items() if k in ALLOWED_KEYS}
    validate_event(ev)
    return ev

def _safe_read_ledger_events(ledger: Ledger) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Optional[str]]:
    """Read ledger events without letting LedgerError/OSError escape."""
    try:
        return ledger.read_events(), None, None
    except (LedgerError, OSError, ValueError) as exc:
        return None, "corrupt_ledger", f"unable to read ledger: {exc}"

def _record_pr_open_failed(ledger: Ledger, *, reason: str, timestamp: float, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Record a post-push PR-open failure without voiding a prior accept (retry open-pr idempotently)."""
    safe_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "pr_open_failed"
    try:
        ev = _build_whitelisted_event("pr_open_failed", timestamp=timestamp, reason=safe_reason, **kwargs)
        ledger.append(ev)
        return ev
    except LedgerError:
        pass
    except OSError:
        return None
    minimal: Dict[str, Any] = {"type": "pr_open_failed", "timestamp": timestamp, "reason": safe_reason}
    for k in ("repo", "commit", "sha", "diff_sha256", "exit_code", "status", "node"):
        val = kwargs.get(k)
        if isinstance(val, str) and val.strip():
            minimal[k] = val.strip()
        elif _is_strict_int(val):
            minimal[k] = val
    try:
        validate_event(minimal)
        ledger.append(minimal)
        return minimal
    except (LedgerError, OSError):
        return None

def _record_reject(ledger: Ledger, *, reason: str, timestamp: float, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Record a whitelisted reject event; falls back to minimal sanitized event so LedgerError never escapes."""
    safe_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "rejected"
    try:
        ev = _build_whitelisted_event("reject", timestamp=timestamp, reason=safe_reason, **kwargs)
        ledger.append(ev)
        return ev
    except LedgerError:
        pass
    except OSError:
        return None

    # Fallback: build minimal reject event keeping only individually-validated safe fields.
    minimal: Dict[str, Any] = {"type": "reject", "timestamp": timestamp, "reason": safe_reason}
    for k in ("repo", "commit", "sha", "diff_sha256", "exit_code", "status"):
        val = kwargs.get(k)
        if val is None:
            continue
        cand = dict(minimal)
        cand[k] = val.strip() if isinstance(val, str) else val
        try:
            validate_event(cand)
            minimal = cand
        except LedgerError:
            continue
    try:
        validate_event(minimal)
        ledger.append(minimal)
        return minimal
    except (LedgerError, OSError):
        return None

__all__ = [name for name in globals() if not name.startswith("__")]
