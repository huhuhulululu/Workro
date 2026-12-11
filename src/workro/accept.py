"""Zero-trust intake, trusted-store review binding, machine rerun, and PR opening (Plan §8.2, §8.4, §10).

Python 3.9 stdlib only. Reuses workro.ledger, workro.scheduler, workro.redclass,
and workro.readings without duplicating their logic or importing unmerged modules.
Every external command (git, gh, verify_commands, local audit entry) goes through one
injectable runner function so tests never touch the network, real remotes, or Orca.

Structural guarantees:
- Strict exact-key schemas per record (verdict, audit record, audit command, model identity,
  writer actual, gh pr view JSON) with zero field aliases, strict int/bool typing, and
  duplicate-key-rejecting JSON decoding; malformed inputs always yield structured reject
  results/events and never escape as unhandled exceptions.
- Trust comes solely from Workro's own state store (<ledger.state_dir>/evidence/) and ledger,
  never from self-declared fields in worker outputs or inline verdicts at implement accept.
"""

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

_FAMILY_ALIASES = {
    "openai": "openai",
    "codex": "openai",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "google": "google",
    "gemini": "google",
    "xai": "xai",
    "grok": "xai",
    "cursor": "cursor",
}

_MODEL_PREFIX_TO_FAMILY = (
    ("anthropic/", "anthropic"),
    ("claude", "anthropic"),
    ("openai/", "openai"),
    ("gpt-", "openai"),
    ("gpt_", "openai"),
    ("o1-", "openai"),
    ("o3-", "openai"),
    ("o4-", "openai"),
    ("codex", "openai"),
    ("google/", "google"),
    ("gemini", "google"),
    ("xai/", "xai"),
    ("x-ai/", "xai"),
    ("grok", "xai"),
    ("cursor/", "cursor"),
    ("cursor-", "cursor"),
    ("composer", "cursor"),
)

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


# ---------------------------------------------------------------------------
# Strict JSON decoding, canonical hashing, and type predicates
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Injectable command runner
# ---------------------------------------------------------------------------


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


def parse_push_credential(raw: Any, *, forbidden_roots: Sequence[Union[str, Path]] = (), push_url: Optional[str] = None) -> Tuple[Optional[PushCredential], Optional[str]]:
    """Validate operator push_credential fail-closed; when push_url is set, enforce exact host match."""
    in_roots = lambda c: bool(forbidden_roots and os.path.isabs(c) and any(os.path.realpath(c) == os.path.realpath(str(r)) or _is_path_within_dir(c, r) for r in forbidden_roots if r))
    if isinstance(raw, PushCredential):
        if raw.env_passthrough and raw.env_values:
            return None, "invalid_push_credential"
        doc: Mapping[str, Any] = {"host": raw.host, "helper": raw.helper, "env_passthrough": dict(raw.env_values) if raw.env_values else list(raw.env_passthrough)}
    elif isinstance(raw, Mapping):
        doc = raw
    else:
        return None, "invalid_push_credential"
    if not set(doc).issubset({"host", "helper", "env_passthrough"}) or not {"host", "helper"}.issubset(doc):
        return None, "invalid_push_credential"
    host, helper = doc["host"], doc["helper"]
    if not _is_clean_str(host) or not _CRED_HOST_RE.fullmatch(host) or (":" in host and not (1 <= int(host.rsplit(":", 1)[1]) <= 65535)):
        return None, "invalid_push_credential"
    if not _is_clean_str(helper) or _SHELL_META_RE.search(helper) or helper.startswith("-") or _redact_error_text(helper) != helper:
        return None, "invalid_push_credential"
    try:
        tokens = shlex.split(helper[1:] if helper.startswith("!") else helper, posix=True)
    except ValueError:
        return None, "invalid_push_credential"
    if not tokens or tokens[0].startswith("-") or ("/" in tokens[0] and not os.path.isabs(tokens[0])) or any("\\" in t or ".." in t.split("/") or t.startswith(("./", "../")) or in_roots(t) for t in tokens):
        return None, "invalid_push_credential"
    env_names, env_vals = [], []
    if "env_passthrough" in doc:
        raw_pass = doc["env_passthrough"]
        bad_key = lambda k: not isinstance(k, str) or not _ENV_NAME_RE.fullmatch(k) or k in _FORBIDDEN_PASSTHROUGH_ENV or k.startswith(("GIT_", "LD_", "DYLD_"))
        if isinstance(raw_pass, Mapping):
            for k, v in raw_pass.items():
                if bad_key(k) or not _is_clean_str(v) or _redact_error_text(v) != v or in_roots(v):
                    return None, "invalid_push_credential"
                env_vals.append((k, v))
        elif isinstance(raw_pass, (list, tuple)):
            for k in raw_pass:
                if bad_key(k):
                    return None, "invalid_push_credential"
                if k not in env_names:
                    env_names.append(k)
        else:
            return None, "invalid_push_credential"
    cred = PushCredential(host.lower(), helper, tuple(env_names), tuple(env_vals))
    return (None, "push_credential_host_mismatch") if (push_url is not None and _https_push_url_host(push_url) != cred.host) else (cred, None)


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


def _read_head_commit(
    repo_path: Union[str, Path],
    runner: Optional[RunnerFn],
    *,
    git_cmd: str = "git",
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve repo_path HEAD commit via an engine-owned clean bare repo (never runs git inside repo_path)."""
    roots: List[str] = []
    try:
        clean_dir, clean_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
            Path(repo_path),
            state_dir=None,
            runner=runner,
            snapshot_roots=roots,
            git_cmd=git_cmd,
            include_source_head=True,
        )
        if f_err is not None or clean_dir is None:
            return None, f_detail or "cannot fetch repo into clean repo"
        res, err = _invoke_runner(
            runner,
            [git_cmd, "-C", str(clean_dir), "rev-parse", "--verify", "refs/heads/src/HEAD^{commit}"],
            env=_clean_git_env(clean_home),
        )
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
    if err is not None or res is None or res.returncode != 0:
        return None, err or (res.stderr.strip() if res else "cannot resolve HEAD commit")
    sha = _normalize_git_sha(res.stdout.strip())
    return (sha, None) if sha is not None else (None, "HEAD did not resolve to a valid commit SHA")


# ---------------------------------------------------------------------------
# Basic validators & lossless git path helpers (P0-1)
# ---------------------------------------------------------------------------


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


def _raw_path_has_forbidden_git_component(raw_path: str) -> bool:
    if not isinstance(raw_path, str) or not raw_path:
        return True
    return any(part.lower() == ".git" for part in raw_path.split("/"))


def _validate_git_literal_path(raw_path: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate a literal git/filesystem path losslessly (P0-1).

    Splits on '/' ONLY. Rejects backslashes, control chars, leading/trailing whitespace,
    empty/dot/parent segments, any '.git' component, or any path that scheduler.normalize_path
    would alter.
    """
    if not isinstance(raw_path, str) or not raw_path:
        return None, "invalid_path"
    if "\\" in raw_path:
        return None, "invalid_path"
    if _has_control_chars(raw_path):
        return None, "invalid_path"
    if raw_path != raw_path.strip():
        return None, "invalid_path"
    if raw_path.startswith("/") or raw_path.endswith("/"):
        return None, "invalid_path"
    for part in raw_path.split("/"):
        if part in ("", ".", ".."):
            return None, "invalid_path"
        if part.lower() == ".git":
            return None, "forbidden_git_path"
    try:
        norm = normalize_path(raw_path)
    except GraphError:
        return None, "invalid_path"
    if norm != raw_path:
        return None, "invalid_path"
    return raw_path, None


def _validate_owned_pattern(raw_pat: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        return validate_owned_entry(raw_pat, strict_canonical=False), None
    except GraphError as exc:
        return None, exc.code or "invalid_owned_files"


def _is_path_within_dir(child: Union[str, Path], parent: Union[str, Path]) -> bool:
    child_real = os.path.realpath(os.path.abspath(str(child)))
    parent_real = os.path.realpath(os.path.abspath(str(parent)))
    return child_real.startswith(parent_real + os.sep)


def _validate_verdict_path(
    verdict_file: Any,
    *,
    state_dir: Optional[Union[str, Path]] = None,
) -> Tuple[Optional[str], bool, Optional[str], Optional[str]]:
    """Validate review verdict path (canonical state_dir path, or legacy relative git path)."""
    if not isinstance(verdict_file, str) or not verdict_file.strip():
        return None, False, "missing_verdict_file", "read-only review intake requires a declared verdict_file"
    is_abs = os.path.isabs(verdict_file)
    lit, lit_err = _validate_git_literal_path(verdict_file[1:] if is_abs else verdict_file)
    if lit_err is not None or lit is None:
        reason = lit_err if lit_err == "forbidden_git_path" else "invalid_verdict_file"
        return None, is_abs, reason, f"invalid verdict_file path: {verdict_file!r}"
    if _is_forbidden_git_config_path(lit):
        return None, is_abs, "forbidden_git_config_change", f"verdict_file cannot target {verdict_file!r}"
    if is_abs:
        if os.path.islink(verdict_file):
            return None, True, "symlink_rejected", "verdict_file must not be a symlink"
        if state_dir is not None and not _is_path_within_dir(verdict_file, state_dir):
            return None, True, "invalid_verdict_file", "verdict_file must reside within Workro state_dir"
        return verdict_file, True, None, None
    return lit, False, None, None


def _is_forbidden_git_config_path(posix_path: str) -> bool:
    parts = posix_path.split("/")
    return bool(parts) and parts[-1].lower() in FORBIDDEN_GIT_CONFIG_FILES


def _literal_segment_matches_glob(literal_seg: str, pattern_seg: str) -> bool:
    n_l, n_p = len(literal_seg), len(pattern_seg)
    memo: Dict[Tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n_l and j == n_p:
            res = True
        elif j < n_p and pattern_seg[j] == "*":
            res = dp(i, j + 1) or (i < n_l and dp(i + 1, j))
        elif i < n_l and j < n_p and pattern_seg[j] == "?":
            res = dp(i + 1, j + 1)
        elif i < n_l and j < n_p and pattern_seg[j] == "[":
            k = j + 1
            neg = False
            if k < n_p and pattern_seg[k] in ("!", "^"):
                neg = True
                k += 1
            if k < n_p and pattern_seg[k] == "]":
                k += 1
            while k < n_p and pattern_seg[k] != "]":
                k += 1
            if k >= n_p:
                res = literal_seg[i] == "[" and dp(i + 1, j + 1)
            else:
                body = pattern_seg[j + 1 + (1 if neg else 0) : k]
                chars: Set[str] = set()
                idx = 0
                while idx < len(body):
                    if idx + 2 < len(body) and body[idx + 1] == "-":
                        lo, hi = ord(body[idx]), ord(body[idx + 2])
                        if lo <= hi:
                            for code in range(lo, hi + 1):
                                chars.add(chr(code))
                        idx += 3
                    else:
                        chars.add(body[idx])
                        idx += 1
                matched = (literal_seg[i] not in chars) if neg else (literal_seg[i] in chars)
                res = matched and dp(i + 1, k + 1)
        elif i < n_l and j < n_p:
            res = literal_seg[i] == pattern_seg[j] and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def _literal_path_matches_pattern(lit_segs: Tuple[str, ...], pat_segs: Tuple[str, ...]) -> bool:
    if not any(any(ch in seg for ch in _GLOB_META_CHARS) for seg in pat_segs):
        return lit_segs == pat_segs or (len(lit_segs) > len(pat_segs) and lit_segs[: len(pat_segs)] == pat_segs)
    if pat_segs[-1] == "**" and len(pat_segs) > 1 and len(lit_segs) < len(pat_segs):
        return False

    n1, n2 = len(lit_segs), len(pat_segs)
    memo: Dict[Tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif j < n2 and pat_segs[j] == "**":
            res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _literal_segment_matches_glob(lit_segs[i], pat_segs[j]) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def path_within_owned_files(changed_path: str, owned_patterns: Sequence[str]) -> bool:
    """Return True iff lossless git literal changed_path is covered by owned_patterns (P0-1)."""
    literal_path, err = _validate_git_literal_path(changed_path)
    if err is not None or literal_path is None:
        return False
    changed_segs = tuple(literal_path.split("/"))
    changed_has_meta = any(ch in literal_path for ch in _GLOB_META_CHARS)

    for pat in owned_patterns:
        norm_pat, perr = _validate_owned_pattern(pat)
        if perr is not None or norm_pat is None:
            continue
        pat_segs = tuple(norm_pat.split("/"))
        if changed_has_meta:
            if _literal_path_matches_pattern(changed_segs, pat_segs):
                return True
            continue
        if not paths_overlap(literal_path, norm_pat):
            continue
        min_required = sum(1 for seg in pat_segs if seg != "**")
        if len(changed_segs) < min_required:
            continue
        if pat_segs[-1] == "**" and len(pat_segs) > 1 and len(changed_segs) < len(pat_segs):
            continue
        return True
    return False


def _tokenize_owned_segment_glob(seg: str, *, case_fold: bool) -> Tuple[Tuple[Any, ...], ...]:
    tokens: List[Tuple[Any, ...]] = []
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not tokens or tokens[-1] != ("star", None):
                tokens.append(("star", None))
            i += 1
        elif ch == "?":
            tokens.append(("any", None))
            i += 1
        elif ch == "[":
            k = i + 1
            neg = False
            if k < n and seg[k] in ("!", "^"):
                neg = True
                k += 1
            if k < n and seg[k] == "]":
                k += 1
            while k < n and seg[k] != "]":
                k += 1
            if k >= n:
                tokens.append(("lit", "["))
                i += 1
            else:
                body = seg[i + 1 + (1 if neg else 0) : k]
                chars: Set[str] = set()
                idx = 0
                while idx < len(body):
                    if idx + 2 < len(body) and body[idx + 1] == "-":
                        lo, hi = ord(body[idx]), ord(body[idx + 2])
                        if lo <= hi:
                            for code in range(lo, hi + 1):
                                c = chr(code)
                                chars.add(c.lower() if case_fold else c)
                        idx += 3
                    else:
                        c = body[idx]
                        chars.add(c.lower() if case_fold else c)
                        idx += 1
                tokens.append(("class", frozenset(chars), neg))
                i = k + 1
        else:
            tokens.append(("lit", ch.lower() if case_fold else ch))
            i += 1
    return tuple(tokens)


def _owned_token_is_empty(tok: Tuple[Any, ...]) -> bool:
    return tok[0] == "class" and not tok[2] and not tok[1]


def _owned_token_intersects(a: Tuple[Any, ...], b: Tuple[Any, ...]) -> bool:
    if _owned_token_is_empty(a) or _owned_token_is_empty(b):
        return False
    ka, kb = a[0], b[0]
    if ka == "any" or kb == "any":
        return True
    if ka == "lit" and kb == "lit":
        return a[1] == b[1]
    if ka == "lit" and kb == "class":
        return (a[1] not in b[1]) if b[2] else (a[1] in b[1])
    if kb == "lit" and ka == "class":
        return (b[1] not in a[1]) if a[2] else (b[1] in a[1])
    if ka == "class" and kb == "class":
        ca, na = a[1], a[2]
        cb, nb = b[1], b[2]
        if not na and not nb:
            return bool(ca & cb)
        if not na and nb:
            return bool(ca - cb)
        if na and not nb:
            return bool(cb - ca)
        return True
    return False


def _owned_segments_intersect(seg_a: str, seg_b: str, *, case_fold: bool) -> bool:
    t1 = _tokenize_owned_segment_glob(seg_a, case_fold=case_fold)
    t2 = _tokenize_owned_segment_glob(seg_b, case_fold=case_fold)
    n1, n2 = len(t1), len(t2)
    memo: Dict[Tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif i < n1 and t1[i][0] == "star":
            res = dp(i + 1, j) or (j < n2 and not _owned_token_is_empty(t2[j]) and dp(i, j + 1))
        elif j < n2 and t2[j][0] == "star":
            res = dp(i, j + 1) or (i < n1 and not _owned_token_is_empty(t1[i]) and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _owned_token_intersects(t1[i], t2[j]) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def _owned_patterns_intersect(segs_a: Tuple[str, ...], segs_b: Tuple[str, ...], *, case_fold: bool) -> bool:
    # Under path_within_owned_files, a literal pattern (no glob meta chars) matches itself
    # and every descendant path under it, equivalent to segs + ("**",).
    if not any(any(ch in seg for ch in _GLOB_META_CHARS) for seg in segs_a):
        segs_a = (*segs_a, "**")
    if not any(any(ch in seg for ch in _GLOB_META_CHARS) for seg in segs_b):
        segs_b = (*segs_b, "**")
    n1, n2 = len(segs_a), len(segs_b)
    memo: Dict[Tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif i < n1 and segs_a[i] == "**":
            res = dp(i + 1, j) or (j < n2 and dp(i, j + 1))
        elif j < n2 and segs_b[j] == "**":
            res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _owned_segments_intersect(segs_a[i], segs_b[j], case_fold=case_fold) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def owned_patterns_overlap(path_a: str, path_b: str) -> bool:
    """Return True iff two owned_files patterns can cover a common path under path_within_owned_files."""
    na = normalize_path(path_a)
    nb = normalize_path(path_b)
    if paths_overlap(na, nb):
        return True
    segs_a = tuple(na.split("/"))
    segs_b = tuple(nb.split("/"))
    return (
        _owned_patterns_intersect(segs_a, segs_b, case_fold=False)
        or _owned_patterns_intersect(segs_a, segs_b, case_fold=True)
    )


# ---------------------------------------------------------------------------
# Strict record validators (exact keys, one typed field per fact, zero aliases)
# ---------------------------------------------------------------------------


def normalize_family(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[cleaned]
    return cleaned if cleaned in VALID_FAMILIES else None


def infer_family_from_model(model_name: Any) -> Optional[str]:
    if not isinstance(model_name, str):
        return None
    cleaned = model_name.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[cleaned]
    for prefix, family in _MODEL_PREFIX_TO_FAMILY:
        if cleaned.startswith(prefix):
            return family
    if "/" in cleaned:
        tail = cleaned.rsplit("/", 1)[-1]
        for prefix, family in _MODEL_PREFIX_TO_FAMILY:
            if tail.startswith(prefix):
                return family
    return None


def _is_clean_str(val: Any) -> bool:
    """Return True iff val is a non-empty string with no leading/trailing whitespace or control chars."""
    return isinstance(val, str) and bool(val) and val == val.strip() and not _has_control_chars(val)


def _validate_strict_verdict(
    doc: Any,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str]]:
    """Validate strict 5-key verdict schema {repo, base, tip, diff_sha256, verdict}."""
    key_err = _check_exact_keys(doc, VERDICT_EXACT_KEYS, "verdict")
    if key_err is not None:
        return None, "invalid_verdict_schema", key_err
    assert isinstance(doc, Mapping)

    repo = doc["repo"]
    base = doc["base"]
    tip = doc["tip"]
    diff_sha = doc["diff_sha256"]
    verdict_val = doc["verdict"]

    if not _is_clean_str(repo) or not _is_valid_repo_name(repo):
        return None, "invalid_verdict_schema", "verdict repo must be canonical owner/name"
    if not _is_clean_str(base):
        return None, "invalid_verdict_schema", "verdict base must be a clean commit SHA"
    norm_base = _normalize_git_sha(base)
    if norm_base is None:
        return None, "invalid_verdict_schema", "verdict base must be a valid commit SHA"
    if not _is_clean_str(tip):
        return None, "invalid_verdict_schema", "verdict tip must be a clean commit SHA"
    norm_tip = _normalize_git_sha(tip)
    if norm_tip is None:
        return None, "invalid_verdict_schema", "verdict tip must be a valid commit SHA"
    if not _is_clean_str(diff_sha):
        return None, "invalid_verdict_schema", "verdict diff_sha256 must be a clean 64-hex SHA-256"
    norm_diff = _normalize_sha256(diff_sha)
    if norm_diff is None:
        return None, "invalid_verdict_schema", "verdict diff_sha256 must be a valid 64-hex SHA-256"
    if not _is_clean_str(verdict_val):
        return None, "invalid_verdict_schema", "verdict decision must be a clean non-empty string"

    clean = {
        "repo": repo,
        "base": norm_base,
        "tip": norm_tip,
        "diff_sha256": norm_diff,
        "verdict": verdict_val,
    }
    return clean, None, None


def _validate_strict_model_identity(
    identity: Any,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Validate strict 3-key model_identity {requested, served, swapped} (zero aliases)."""
    key_err = _check_exact_keys(identity, MODEL_IDENTITY_EXACT_KEYS, "model_identity")
    if key_err is not None:
        return None, None, "invalid_model_identity", key_err
    assert isinstance(identity, Mapping)

    requested, served, swapped = identity["requested"], identity["served"], identity["swapped"]
    if not _is_clean_str(requested) or not _is_clean_str(served) or not _is_strict_bool(swapped):
        return (
            None,
            None,
            "invalid_model_identity",
            "model_identity requires clean non-empty requested/served strings and strict bool swapped",
        )

    if swapped is True:
        return None, served, "model_swapped", "reviewer model was swapped (swapped=true)"

    served_family = infer_family_from_model(served)
    if served_family is None:
        return None, served, "unknown_reviewer_family", f"unable to determine reviewer family from served model {served!r}"

    inferred_req_fam = infer_family_from_model(requested)
    if inferred_req_fam is not None and inferred_req_fam != served_family:
        return (
            served_family,
            served,
            "model_swapped",
            f"requested family {inferred_req_fam!r} differs from served family {served_family!r}",
        )
    return served_family, served, None, None


def _validate_strict_audit_record(
    doc: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Validate strict audit record schema captured by Workro from trusted local audit entry."""
    key_err = _check_exact_keys(doc, AUDIT_RECORD_EXACT_KEYS, "audit_record")
    if key_err is not None:
        return None, "invalid_audit_record", key_err
    assert isinstance(doc, Mapping)

    session = doc["session"]
    node = doc["node"]
    repo = doc["repo"]
    base = doc["base"]
    tip = doc["tip"]
    diff_sha = doc["diff_sha256"]
    commands = doc["commands"]
    identity = doc["model_identity"]

    if not _is_clean_str(session):
        return None, "invalid_audit_record", "audit_record session must be a clean non-empty string"
    if not _is_clean_str(node):
        return None, "invalid_audit_record", "audit_record node must be a clean non-empty string"
    if not _is_clean_str(repo) or not _is_valid_repo_name(repo):
        return None, "invalid_audit_record", "audit_record repo must be canonical owner/name"
    if not _is_clean_str(base) or not _is_clean_str(tip) or not _is_clean_str(diff_sha):
        return None, "invalid_audit_record", "audit_record base, tip, and diff_sha256 must be clean digests"
    norm_base = _normalize_git_sha(base)
    norm_tip = _normalize_git_sha(tip)
    norm_diff = _normalize_sha256(diff_sha)
    if norm_base is None or norm_tip is None or norm_diff is None:
        return None, "invalid_audit_record", "audit_record base, tip, and diff_sha256 must be valid digests"

    if not isinstance(commands, list) or len(commands) == 0:
        return None, "invalid_audit_record", "audit_record commands must be a non-empty list"

    clean_cmds: List[Dict[str, Any]] = []
    for idx, entry in enumerate(commands):
        ck_err = _check_exact_keys(entry, AUDIT_COMMAND_EXACT_KEYS, f"audit_record.commands[{idx}]")
        if ck_err is not None:
            return None, "invalid_audit_record", ck_err
        cmd_s, exit_code, stdout_s = entry["command"], entry["exit_code"], entry["stdout"]
        if not _is_nonempty_str(cmd_s):
            return None, "invalid_audit_record", f"commands[{idx}].command must be non-empty string"
        if not _is_strict_int(exit_code):
            return None, "invalid_audit_record", f"commands[{idx}].exit_code must be strict int (not bool/float)"
        if not isinstance(stdout_s, str):
            return None, "invalid_audit_record", f"commands[{idx}].stdout must be string"
        clean_cmds.append({"command": cmd_s.strip(), "exit_code": exit_code, "stdout": stdout_s})

    id_key_err = _check_exact_keys(identity, MODEL_IDENTITY_EXACT_KEYS, "audit_record.model_identity")
    if id_key_err is not None:
        return None, "invalid_audit_record", id_key_err
    if (
        not _is_clean_str(identity["requested"])
        or not _is_clean_str(identity["served"])
        or not _is_strict_bool(identity["swapped"])
    ):
        return None, "invalid_audit_record", "audit_record.model_identity has invalid field types"

    clean = {
        "session": session,
        "node": node,
        "repo": repo,
        "base": norm_base,
        "tip": norm_tip,
        "diff_sha256": norm_diff,
        "commands": clean_cmds,
        "model_identity": {
            "requested": identity["requested"],
            "served": identity["served"],
            "swapped": identity["swapped"],
        },
    }
    return clean, None, None


# ---------------------------------------------------------------------------
# Workro's own trusted evidence store (<ledger.state_dir>/evidence/)
# ---------------------------------------------------------------------------


def _store_file_path(ledger: Ledger, subdir: str, node: str) -> Path:
    node_key = hashlib.sha256(node.encode("utf-8")).hexdigest()
    return Path(ledger.state_dir) / "evidence" / subdir / f"{node_key}.json"


def _write_store_json_atomic(path: Path, payload_bytes: bytes) -> Optional[str]:
    """Atomically write regular JSON file inside Workro's state dir; refuse symlinks."""
    try:
        evidence_root = path.parent.parent
        for d in (evidence_root, path.parent):
            if os.path.lexists(d):
                st = os.lstat(d)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    return f"store directory is invalid or symlink: {d.name}"
            else:
                os.makedirs(d, exist_ok=True)
        if os.path.lexists(path):
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return "store target file is invalid or symlink"
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(payload_bytes)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp_name, str(path))
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        return f"failed to write Workro evidence store ({exc.__class__.__name__})"
    return None


def _read_store_json_strict(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Read and strictly decode a regular non-symlink JSON file from Workro's evidence store."""
    try:
        st = os.lstat(path)
    except OSError:
        return None, None, "store record not found"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, None, "store record is not a regular file"
    try:
        raw_bytes = path.read_bytes()
        raw_text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None, None, "store record unreadable or invalid UTF-8"
    doc, parse_err = _loads_json_strict(raw_text)
    if parse_err is not None or doc is None:
        return None, None, parse_err or "store record invalid JSON"
    return doc, hashlib.sha256(raw_bytes).hexdigest(), None


def capture_review_audit(
    *,
    ledger: Ledger,
    node: str,
    session: str,
    repo: str,
    base_sha: str,
    tip_sha: str,
    diff_sha256: str,
    audit_argv: Optional[Sequence[str]] = None,
    repo_path: Optional[Union[str, Path]] = None,
    requested_model: Optional[str] = None,
    served_model: Optional[str] = None,
    swapped: Optional[bool] = None,
    cwd: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
    timeout_s: float = DEFAULT_CMD_TIMEOUT_S,
) -> AuditCaptureResult:
    """Capture a strict review audit record (via audit_argv or live repo diff) into Workro's store."""
    if not isinstance(ledger, Ledger):
        return AuditCaptureResult(ok=False, reason="invalid_ledger", detail="ledger must be a Ledger instance")
    if not _is_nonempty_str(node) or _has_control_chars(node):
        return AuditCaptureResult(ok=False, reason="invalid_node", detail="node must be a non-empty string")
    if not _is_nonempty_str(session) or _has_control_chars(session):
        return AuditCaptureResult(ok=False, reason="invalid_session", detail="session must be a non-empty string")
    if not _is_valid_repo_name(repo):
        return AuditCaptureResult(ok=False, reason="invalid_repo", detail="repo must be canonical owner/name")
    norm_base = _normalize_git_sha(base_sha)
    norm_tip = _normalize_git_sha(tip_sha)
    norm_diff = _normalize_sha256(diff_sha256)
    if norm_base is None or norm_tip is None or norm_diff is None:
        return AuditCaptureResult(ok=False, reason="invalid_digest", detail="base_sha, tip_sha, diff_sha256 must be valid")

    clean_node = node.strip()
    clean_session = session.strip()
    norm_repo = repo.strip()

    def _cap_fail(reason: str, detail: Optional[str]) -> AuditCaptureResult:
        return AuditCaptureResult(ok=False, reason=reason, detail=detail, node=clean_node, session=clean_session)

    if audit_argv is not None:
        if isinstance(audit_argv, (str, bytes)) or not isinstance(audit_argv, Sequence) or len(audit_argv) == 0:
            return AuditCaptureResult(ok=False, reason="invalid_audit_argv", detail="audit_argv must be non-empty argv sequence")
        if not all(_is_nonempty_str(a) and "\x00" not in a for a in audit_argv):
            return AuditCaptureResult(ok=False, reason="invalid_audit_argv", detail="audit_argv items must be non-empty strings")

        res, err = _invoke_runner(
            runner,
            list(audit_argv),
            cwd=str(cwd) if cwd is not None else None,
            env=_clean_git_env(),
            timeout=timeout_s,
        )
        if err is not None or res is None or res.returncode != 0:
            return _cap_fail("audit_entry_failed", err or (res.stderr.strip() if res else "local audit entry failed"))

        raw_doc, json_err = _loads_json_strict(res.stdout)
        if json_err is not None or raw_doc is None:
            return _cap_fail("invalid_audit_record", json_err or "local audit entry emitted invalid JSON")
    elif repo_path is not None:
        if not isinstance(repo_path, (str, Path)) or not str(repo_path).strip():
            return _cap_fail("invalid_worker_path", "repo_path must be non-empty")
        if not _is_clean_str(requested_model) or not _is_clean_str(served_model):
            return _cap_fail("invalid_model_identity", "requested_model and served_model must be clean non-empty strings")
        if swapped is not None and not _is_strict_bool(swapped):
            return _cap_fail("invalid_model_identity", "swapped must be a strict bool")
        actual_diff_sha, diff_text, diff_err = compute_diff_sha256(repo_path, norm_base, norm_tip, runner=runner)
        if diff_err is not None or actual_diff_sha is None or diff_text is None:
            return _cap_fail(diff_err or "diff_compute_failed", "failed to compute review diff for audit capture")
        if actual_diff_sha != norm_diff:
            return _cap_fail("audit_binding_mismatch", "computed diff_sha256 does not match requested diff_sha256")
        raw_doc = {
            "session": clean_session,
            "node": clean_node,
            "repo": norm_repo,
            "base": norm_base,
            "tip": norm_tip,
            "diff_sha256": norm_diff,
            "commands": [{"command": f"git diff {norm_base}..{norm_tip}", "exit_code": 0, "stdout": diff_text}],
            "model_identity": {
                "requested": requested_model,
                "served": served_model,
                "swapped": (served_model != requested_model) if swapped is None else swapped,
            },
        }
    else:
        return AuditCaptureResult(ok=False, reason="invalid_audit_argv", detail="audit_argv or repo_path is required")

    clean_doc, val_reason, val_detail = _validate_strict_audit_record(raw_doc)
    if val_reason is not None or clean_doc is None:
        return _cap_fail(val_reason or "invalid_audit_record", val_detail)

    if (
        clean_doc["session"] != clean_session
        or clean_doc["node"] != clean_node
        or clean_doc["repo"] != norm_repo
        or clean_doc["base"] != norm_base
        or clean_doc["tip"] != norm_tip
        or clean_doc["diff_sha256"] != norm_diff
    ):
        return _cap_fail("audit_binding_mismatch", "captured audit record binding fields do not match requested session/node/repo/base/tip/diff")

    payload = _canonical_json_bytes(clean_doc)
    audit_sha = hashlib.sha256(payload).hexdigest()
    target = _store_file_path(ledger, "audits", clean_node)
    with ledger.exclusive_lock():
        w_err = _write_store_json_atomic(target, payload)
    if w_err is not None:
        return _cap_fail("store_write_failed", w_err)

    return AuditCaptureResult(
        ok=True,
        node=clean_node,
        session=clean_session,
        audit_sha256=audit_sha,
        store_path=str(target),
    )


def _load_trusted_audit_record(
    ledger: Ledger,
    node: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str], Optional[str]]:
    """Load and validate a stored trusted audit record from Workro's own state dir."""
    path = _store_file_path(ledger, "audits", node)
    raw_doc, raw_sha, read_err = _read_store_json_strict(path)
    if read_err is not None or raw_doc is None or raw_sha is None:
        return None, None, "missing_audit_record", read_err or "trusted audit record missing in Workro store"
    clean_doc, val_reason, val_detail = _validate_strict_audit_record(raw_doc)
    if val_reason is not None or clean_doc is None:
        return None, None, val_reason or "invalid_audit_record", val_detail
    if clean_doc["node"] != node:
        return None, None, "audit_binding_mismatch", "stored audit record node id mismatch"
    return clean_doc, raw_sha, None, None


def _store_accepted_review_record(
    ledger: Ledger,
    *,
    node: str,
    session: str,
    repo: str,
    base_sha: str,
    tip_sha: str,
    diff_sha256: str,
    verdict_doc: Dict[str, str],
    verdict_sha256: str,
    audit_sha256: str,
    served_family: str,
    served_model: str,
) -> Optional[str]:
    rec = {
        "node": node,
        "session": session,
        "repo": repo,
        "base": base_sha,
        "tip": tip_sha,
        "diff_sha256": diff_sha256,
        "verdict_sha256": verdict_sha256,
        "verdict": verdict_doc,
        "audit_sha256": audit_sha256,
        "served_family": served_family,
        "served_model": served_model,
    }
    target = _store_file_path(ledger, "accepted_reviews", node)
    return _write_store_json_atomic(target, _canonical_json_bytes(rec))


def _load_accepted_review_record(
    ledger: Ledger,
    node: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Load and verify integrity of an accepted review record from Workro's own store."""
    path = _store_file_path(ledger, "accepted_reviews", node)
    raw_doc, _sha, read_err = _read_store_json_strict(path)
    if read_err is not None or raw_doc is None:
        return None, "missing_reviewer_intake_proof", read_err or "accepted review record missing in Workro store"

    key_err = _check_exact_keys(raw_doc, ACCEPTED_REVIEW_EXACT_KEYS, "accepted_review")
    if key_err is not None:
        return None, "invalid_accepted_review", key_err

    vdoc, v_reason, v_detail = _validate_strict_verdict(raw_doc["verdict"])
    if v_reason is not None or vdoc is None:
        return None, v_reason or "invalid_verdict_schema", v_detail

    stored_vsha = _normalize_sha256(raw_doc["verdict_sha256"])
    recomputed_vsha = _canonical_sha256(vdoc)
    if stored_vsha is None or stored_vsha != recomputed_vsha:
        return None, "verdict_digest_mismatch", "stored accepted review verdict digest mismatch"

    stored_asha = _normalize_sha256(raw_doc["audit_sha256"])
    if stored_asha is None:
        return None, "audit_digest_mismatch", "stored accepted review audit_sha256 invalid"

    if (
        raw_doc["node"] != node
        or not _is_nonempty_str(raw_doc["session"])
        or not _is_valid_repo_name(raw_doc["repo"])
        or _normalize_git_sha(raw_doc["base"]) is None
        or _normalize_git_sha(raw_doc["tip"]) is None
        or _normalize_sha256(raw_doc["diff_sha256"]) is None
        or normalize_family(raw_doc["served_family"]) is None
        or not _is_nonempty_str(raw_doc["served_model"])
    ):
        return None, "invalid_accepted_review", "stored accepted review has invalid metadata fields"

    return raw_doc, None, None


# ---------------------------------------------------------------------------
# 1. Zero-trust worktree intake & pinned tip tree verification (Plan §8.4)
# ---------------------------------------------------------------------------


def _symlink_ancestors(
    path: Union[str, Path], *, base_dir: Optional[Union[str, Path]] = None
) -> Optional[Set[str]]:
    """Collect symlink components along path without collapsing sym/..; returns None if path is empty/NUL."""
    raw = str(path)
    if not raw or "\x00" in raw:
        return None
    syms: Set[str] = set()
    if os.path.isabs(raw):
        cur = os.path.sep
    else:
        anchor_src = base_dir if base_dir is not None else os.getcwd()
        base_syms = _symlink_ancestors(anchor_src)
        if base_syms is None:
            return None
        syms.update(base_syms)
        raw_base = str(anchor_src)
        cur = os.path.normpath(raw_base) if os.path.isabs(raw_base) else os.path.normpath(os.path.join(os.getcwd(), raw_base))
    for seg in (p for p in raw.split(os.path.sep) if p and p != "."):
        cur = os.path.dirname(cur) if seg == ".." else os.path.join(cur, seg)
        if os.path.islink(cur):
            syms.add(cur)
    return syms


def _has_symlink_component(path: Union[str, Path], *, base_dir: Optional[Union[str, Path]] = None) -> bool:
    """Return True if path is invalid or any component is a symlink without collapsing sym/.. first."""
    syms = _symlink_ancestors(path, base_dir=base_dir)
    return syms is None or bool(syms)


def _is_linked_worktree_dot_git(worker_dir: Union[str, Path]) -> bool:
    """Return True if worker_dir (or its symlink target) uses a linked worktree .git file."""
    try:
        w_st = os.lstat(worker_dir)
    except (OSError, ValueError):
        return False
    base = Path(os.path.realpath(str(worker_dir))) if stat.S_ISLNK(w_st.st_mode) else Path(worker_dir)
    try:
        dg_st = os.stat(base / ".git")
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(dg_st.st_mode)


def _read_regular_bytes_nofollow(
    path: Path,
    *,
    max_bytes: int = 4096,
    anchor_dir: Optional[Path] = None,
    reject_dir_symlinks: bool = True,
    require_single_link: bool = False,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Open and read a bounded regular file walking directories with O_NOFOLLOW|O_DIRECTORY.

    Returns (data, None) on success or (None, err_code) where err_code is one of:
    'symlink', 'not_regular', 'hardlink', 'too_large', 'unreadable'.
    """
    raw_path = str(path)
    if not raw_path or "\x00" in raw_path:
        return None, "unreadable"
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    dfd = -1
    try:
        if anchor_dir is not None:
            rel = os.path.relpath(os.path.normpath(raw_path), os.path.normpath(str(anchor_dir)))
            if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
                return None, "unreadable"
            walk = [p for p in os.path.realpath(str(anchor_dir)).split(os.sep) if p] + [
                p for p in rel.split(os.sep) if p and p != "."
            ]
        elif reject_dir_symlinks:
            abs_p = os.path.normpath(raw_path if os.path.isabs(raw_path) else os.path.join(os.getcwd(), raw_path))
            walk = [p for p in abs_p.split(os.sep) if p and p != "."]
        else:
            walk = []
            try:
                fd = os.open(raw_path, leaf_flags)
            except OSError as exc:
                return None, ("symlink" if exc.errno == errno.ELOOP else "unreadable")
        if walk:
            dfd = os.open(os.sep, dir_flags)
            for seg in walk[:-1]:
                try:
                    nxt = os.open(seg, dir_flags, dir_fd=dfd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        try:
                            if stat.S_ISLNK(os.stat(seg, dir_fd=dfd, follow_symlinks=False).st_mode):
                                return None, "symlink"
                        except OSError:
                            pass
                    return None, "unreadable"
                os.close(dfd)
                dfd = nxt
            try:
                fd = os.open(walk[-1], leaf_flags, dir_fd=dfd)
            except OSError as exc:
                return None, ("symlink" if exc.errno == errno.ELOOP else "unreadable")
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not_regular"
        if require_single_link and st.st_nlink != 1:
            return None, "hardlink"
        if st.st_size > max_bytes:
            return None, "too_large"
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except (OSError, ValueError):
        return None, "unreadable"
    finally:
        if dfd >= 0:
            os.close(dfd)
        if fd >= 0:
            os.close(fd)
    return (None, "too_large") if len(data) > max_bytes else (data, None)


def _read_small_regular_text(
    path: Path,
    max_bytes: int = 4096,
    *,
    anchor_dir: Optional[Path] = None,
    reject_dir_symlinks: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    raw, err = _read_regular_bytes_nofollow(
        path, max_bytes=max_bytes, anchor_dir=anchor_dir, reject_dir_symlinks=reject_dir_symlinks
    )
    if err is not None or raw is None or b"\x00" in raw:
        return None, err or "unreadable"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "invalid_utf8"


def _lstat_mode(path: Union[str, Path]) -> Optional[int]:
    try:
        return os.lstat(path).st_mode
    except (OSError, ValueError):
        return None


def _is_non_symlink_dir(path: Union[str, Path]) -> bool:
    mode = _lstat_mode(path)
    return mode is not None and not stat.S_ISLNK(mode) and stat.S_ISDIR(mode)


def _check_git_dir_contents(git_dir: Path, names: Tuple[str, ...]) -> Tuple[Optional[str], Optional[str]]:
    for name in names:
        inner = git_dir / name
        if not os.path.lexists(inner):
            continue
        mode = _lstat_mode(inner)
        if mode is None or stat.S_ISLNK(mode):
            return "shared_git_dir", f"worker .git/{name} is unreadable or symlink"
    alternates = git_dir / "objects" / "info" / "alternates"
    if os.path.lexists(alternates):
        alt_text, alt_err = _read_small_regular_text(alternates, anchor_dir=git_dir)
        if alt_err is not None or alt_text is None or alt_text.strip():
            return "shared_git_dir", "worker .git alternates entry is invalid or non-empty"
    return None, None


def _check_git_index_flags(index_path: Path, *, anchor_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    """Inspect .git/index in Python for assume-unchanged (0x8000) and skip-worktree (ext 0x4000)."""
    if not os.path.lexists(index_path):
        return None, None
    data, err = _read_regular_bytes_nofollow(index_path, max_bytes=32 * 1024 * 1024, anchor_dir=anchor_dir)
    if err is not None or data is None or len(data) < 12 or data[:4] != b"DIRC":
        return "worktree_unreadable", f"unable to read git index safely: {err or 'malformed header'}"
    ver, count = struct.unpack(">II", data[4:12])
    if ver not in (2, 3, 4):
        return "index_flag_rejected", f"unsupported git index version {ver}"
    pos = 12
    for _ in range(count):
        if pos + 62 > len(data):
            return "worktree_unreadable", "truncated git index entry"
        flags = struct.unpack(">H", data[pos + 60 : pos + 62])[0]
        if flags & 0x8000:
            return "index_flag_rejected", "disallowed git index assume-unchanged flag"
        hdr = 62
        if ver >= 3 and (flags & 0x4000):
            if pos + 64 > len(data):
                return "worktree_unreadable", "truncated extended git index entry"
            if struct.unpack(">H", data[pos + 62 : pos + 64])[0] & 0x4000:
                return "index_flag_rejected", "disallowed git index skip-worktree flag"
            hdr = 64
        p = pos + hdr
        if ver == 4:
            while p < len(data) and (data[p] & 0x80):
                p += 1
            p += 1
        nul = data.find(b"\x00", p)
        if nul < 0:
            return "worktree_unreadable", "unterminated git index entry path"
        pos = (nul + 1) if ver == 4 else (pos + (nul - pos + 1) + ((8 - ((nul - pos + 1) % 8)) % 8))
    return None, None


def _resolve_common_git_dir_pure(
    repo_path: Union[str, Path], *, reject_symlink_components: bool
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve a repository's common git dir purely on disk without invoking git."""
    repo_dir = Path(repo_path)
    if reject_symlink_components and _has_symlink_component(repo_dir):
        return None, "shared_git_dir", "registered repo path contains a symlink component"
    if not _is_non_symlink_dir(repo_dir):
        return None, "shared_git_dir", "registered repo path must be a non-symlink directory"
    dot_git = repo_dir / ".git"
    if os.path.lexists(dot_git):
        if not _is_non_symlink_dir(dot_git):
            return None, "shared_git_dir", "registered repo .git must be a non-symlink directory"
        common = dot_git
    else:
        hm = _lstat_mode(repo_dir / "HEAD")
        if hm is None or stat.S_ISLNK(hm) or not stat.S_ISREG(hm) or not _is_non_symlink_dir(repo_dir / "objects"):
            return None, "shared_git_dir", "registered repo lacks valid .git or bare git layout"
        common = repo_dir
    err, detail = _check_git_dir_contents(common, ("objects", "refs", "HEAD", "config", "hooks", "worktrees"))
    return (None, err, detail) if err is not None else (os.path.realpath(str(common)), None, None)


def _is_safe_git_ref_name(ref_name: str) -> bool:
    return (
        bool(ref_name)
        and ref_name.startswith("refs/")
        and not _has_control_chars(ref_name)
        and "\\" not in ref_name
        and not any(ch.isspace() for ch in ref_name)
        and not ref_name.endswith("/")
        and "//" not in ref_name
        and all(p and p not in (".", "..") and not p.startswith(".") for p in ref_name.split("/"))
    )


def _resolve_head_sha_from_git_dirs(
    git_dir: Path, common_dir: Path, *, reject_dir_symlinks: bool = True
) -> Tuple[Optional[str], Optional[str]]:
    """Read HEAD text from git_dir and resolve refs/packed-refs from common_dir without git; 40-hex only."""
    anchor_g = None if reject_dir_symlinks else git_dir
    anchor_c = None if reject_dir_symlinks else common_dir
    text, err = _read_small_regular_text(git_dir / "HEAD", anchor_dir=anchor_g, reject_dir_symlinks=reject_dir_symlinks)
    if err is not None or text is None:
        return None, f"HEAD invalid: {err}"
    cur, seen = text.strip(), set()
    for _ in range(8):
        if _HEX40_RE.match(cur):
            return cur.lower(), None
        if not cur.startswith("ref:"):
            return None, "HEAD did not resolve to a 40-hex commit SHA"
        ref = cur[4:].strip()
        if not _is_safe_git_ref_name(ref) or ref in seen:
            return None, f"invalid or cyclic symbolic ref: {ref!r}"
        seen.add(ref)
        loose = common_dir / ref
        if os.path.lexists(loose):
            if reject_dir_symlinks and _has_symlink_component(loose):
                return None, f"ref path contains a symlink component: {ref}"
            lt, le = _read_small_regular_text(loose, anchor_dir=anchor_c, reject_dir_symlinks=reject_dir_symlinks)
            if le is not None or lt is None:
                return None, f"loose ref {ref} invalid: {le}"
            cur = lt.strip()
            continue
        packed = common_dir / "packed-refs"
        if os.path.lexists(packed):
            pt, pe = _read_small_regular_text(packed, max_bytes=16 * 1024 * 1024, anchor_dir=anchor_c, reject_dir_symlinks=reject_dir_symlinks)
            if pe is not None or pt is None:
                return None, f"packed-refs invalid: {pe}"
            for line in pt.splitlines():
                s = line.strip()
                if not s or s.startswith(("#", "^")):
                    continue
                parts = s.split(None, 1)
                if len(parts) == 2 and parts[1] == ref:
                    return (parts[0].lower(), None) if _HEX40_RE.match(parts[0]) else (None, "packed-refs entry is not 40-hex")
        return None, f"unresolvable HEAD ref: {ref}"
    return None, "symbolic ref depth exceeded"


@dataclass(frozen=True)
class ValidatedWorktreeGit:
    is_linked: bool
    git_dir: Path
    common_dir: Path
    source_repo: Path
    head_sha: Optional[str]


def resolve_worktree_git_source(
    worker_dir: Path,
    *,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
) -> Tuple[Optional[ValidatedWorktreeGit], Optional[str], Optional[str]]:
    """Single pure-Python entry validator for both linked worktrees (.git file) and legacy standalone clones (.git dir)."""
    w_mode = _lstat_mode(worker_dir)
    if w_mode is None:
        return None, "invalid_worker_path", "worker_path does not exist or is unreadable"
    if stat.S_ISLNK(w_mode):
        return (None, "shared_git_dir", "linked worktree path must not be a symlink") if _is_linked_worktree_dot_git(worker_dir) else (None, "symlink_rejected", "worker_path itself must not be a symlink")
    if not stat.S_ISDIR(w_mode):
        return None, "invalid_worker_path", "worker_path must be a directory"

    dot_git = worker_dir / ".git"
    dg_mode = _lstat_mode(dot_git)
    if dg_mode is None or stat.S_ISLNK(dg_mode):
        return None, "shared_git_dir", "worker .git missing or symlink"
    worker_real = os.path.realpath(str(worker_dir))

    if stat.S_ISREG(dg_mode):
        if main_repo_path is None or not isinstance(expected_worktree_path, (str, Path)) or not str(expected_worktree_path).strip():
            return None, "shared_git_dir", "linked worktree requires registered repo and recorded submit worktree_path"
        if _has_symlink_component(worker_dir) or _has_symlink_component(expected_worktree_path):
            return None, "shared_git_dir", "linked worktree path contains a symlink component"
        if not _is_non_symlink_dir(expected_worktree_path) or worker_real != os.path.realpath(str(expected_worktree_path)):
            return None, "shared_git_dir", "linked worktree path does not match recorded submit worktree_path"
        dg_text, read_err = _read_small_regular_text(dot_git, reject_dir_symlinks=True)
        raw_line = dg_text.strip() if dg_text is not None else ""
        if read_err is not None or "\n" in raw_line or not raw_line.startswith("gitdir:"):
            return None, "shared_git_dir", "worker .git file must contain a single gitdir pointer"
        declared = raw_line[7:].strip()
        if not declared or _has_control_chars(declared) or _has_symlink_component(declared, base_dir=worker_dir):
            return None, "shared_git_dir", "linked worktree gitdir target is invalid or contains symlink"
        raw_gd = declared if os.path.isabs(declared) else os.path.normpath(os.path.join(str(worker_dir), declared))
        if not _is_non_symlink_dir(raw_gd):
            return None, "shared_git_dir", "linked worktree gitdir target must be a non-symlink directory"
        gd_real = os.path.realpath(raw_gd)

        main_common, m_err, m_detail = _resolve_common_git_dir_pure(main_repo_path, reject_symlink_components=True)
        if m_err is not None or main_common is None:
            return None, m_err or "shared_git_dir", m_detail
        wt_root = os.path.join(main_common, "worktrees")
        if (
            worker_real == os.path.realpath(str(main_repo_path))
            or _has_symlink_component(wt_root)
            or not _is_non_symlink_dir(wt_root)
            or os.path.dirname(gd_real) != os.path.realpath(wt_root)
        ):
            return None, "shared_git_dir", "linked worktree gitdir does not resolve under registered repo common git dir"
        gd_path = Path(gd_real)
        c_err, c_detail = _check_git_dir_contents(gd_path, ("commondir", "gitdir", "HEAD", "index", "config", "hooks", "objects", "refs"))
        if c_err is not None:
            return None, c_err, c_detail
        for ptr_name, expected in (("gitdir", os.path.realpath(str(dot_git))), ("commondir", main_common)):
            pr, pe = _read_small_regular_text(gd_path / ptr_name, reject_dir_symlinks=True)
            pv = pr.strip() if pr is not None else ""
            if pe is not None or not pv or "\n" in pv or _has_control_chars(pv) or _has_symlink_component(pv, base_dir=gd_real):
                return None, "shared_git_dir", f"linked worktree admin {ptr_name} invalid"
            pabs = pv if os.path.isabs(pv) else os.path.normpath(os.path.join(gd_real, pv))
            if os.path.realpath(pabs) != expected:
                return None, "shared_git_dir", f"linked worktree admin {ptr_name} mismatches expected path"
        head_sha, _ = _resolve_head_sha_from_git_dirs(gd_path, Path(main_common), reject_dir_symlinks=True)
        return ValidatedWorktreeGit(True, gd_path, Path(main_common), Path(os.path.realpath(str(main_repo_path))), head_sha), None, None

    if not stat.S_ISDIR(dg_mode) or os.path.lexists(dot_git / "commondir"):
        return None, "shared_git_dir", "worker .git must be an isolated directory or valid linked worktree file"
    c_err, c_detail = _check_git_dir_contents(dot_git, ("objects", "refs", "HEAD", "config", "hooks"))
    if c_err is not None:
        return None, c_err, c_detail
    if main_repo_path is not None:
        main_common, m_err, m_detail = _resolve_common_git_dir_pure(main_repo_path, reject_symlink_components=False)
        if m_err is not None or main_common is None:
            return None, m_err or "shared_git_dir", m_detail
        if worker_real == os.path.realpath(str(main_repo_path)) or os.path.realpath(str(dot_git)) == main_common:
            return None, "shared_git_dir", "worker tree shares .git common dir with main repo"
    head_sha, _ = _resolve_head_sha_from_git_dirs(dot_git, dot_git, reject_dir_symlinks=False)
    return ValidatedWorktreeGit(False, dot_git, dot_git, worker_dir, head_sha), None, None


def _ensure_and_fetch_clean_repo(
    source_repo: Path,
    *,
    state_dir: Optional[Union[str, Path]],
    runner: Optional[RunnerFn],
    snapshot_roots: List[str],
    git_cmd: str = "git",
    include_source_head: bool = True,
) -> Tuple[Optional[Path], Optional[str], Optional[str], Optional[str]]:
    """Fetch source_repo into an engine-exclusive clean bare repo (no hooks, no lazy fetch, no global/system config)."""
    source_real = os.path.realpath(str(source_repo))
    if state_dir is not None:
        base = Path(os.path.realpath(str(state_dir))) / "clean-repos"
        if os.path.islink(base):
            return None, None, "git_error", "clean-repos directory must not be a symlink"
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = hashlib.sha256(source_real.encode("utf-8")).hexdigest()[:24]
        clean_dir, clean_home, lock_path = base / f"{key}.git", str(base / "home"), base / f"{key}.lock"
    else:
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="workro-clean-"))
        snapshot_roots.append(tmp)
        clean_dir, clean_home, lock_path = Path(tmp) / "repo.git", os.path.join(tmp, "home"), Path(tmp) / "repo.lock"
    if os.path.islink(clean_dir) or os.path.islink(clean_home):
        return None, None, "git_error", "engine clean repo path must not be a symlink"
    os.makedirs(clean_home, exist_ok=True, mode=0o700)
    git_env = _clean_git_env(clean_home)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            if not (clean_dir / "HEAD").is_file():
                clean_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                ires, ierr = _invoke_runner(runner, [git_cmd, "init", "--bare", "--template=", str(clean_dir)], env=git_env)
                if ierr is not None or ires is None or ires.returncode != 0:
                    return None, None, "git_error", ierr or (ires.stderr.strip() if ires else "git init --bare failed")
                shutil.rmtree(clean_dir / "hooks", ignore_errors=True)
            refspecs = ["+refs/heads/*:refs/heads/src/heads/*", "+refs/tags/*:refs/heads/src/tags/*"]
            if include_source_head:
                refspecs.append("+HEAD:refs/heads/src/HEAD")
            elif (clean_dir / "refs" / "heads" / "src" / "HEAD").is_file() or (clean_dir / "packed-refs").is_file():
                ures, uerr = _invoke_runner(runner, [git_cmd, "-C", str(clean_dir), "update-ref", "-d", "refs/heads/src/HEAD"], env=git_env)
                if uerr is not None or ures is None or ures.returncode != 0:
                    return None, None, "git_error", uerr or (ures.stderr.strip() if ures else "git update-ref -d failed")
            fres, ferr = _invoke_runner(
                runner,
                [git_cmd, "-C", str(clean_dir), "-c", "protocol.ext.allow=never", "fetch", "--no-tags", "--prune", "--", source_real, *refspecs],
                env=git_env,
            )
            if ferr is not None or fres is None or fres.returncode != 0:
                return None, None, "fetch_failed", ferr or (fres.stderr.strip() if fres else "git fetch failed")
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    return clean_dir, clean_home, None, None


def _verify_tip_in_clean_repo(
    clean_repo_dir: Path, tip_sha: str, *, clean_home: Optional[str], runner: Optional[RunnerFn], git_cmd: str = "git"
) -> Tuple[Optional[str], Optional[str]]:
    """Verify tip_sha is a valid commit reachable from fetched refs inside the engine clean repo."""
    git_env = _clean_git_env(clean_home)
    vres, verr = _invoke_runner(runner, [git_cmd, "-C", str(clean_repo_dir), "rev-parse", "--verify", f"{tip_sha}^{{commit}}"], env=git_env)
    if verr is not None or vres is None or vres.returncode != 0 or vres.stdout.strip().lower() != tip_sha:
        return "unreachable_tip", "tip SHA is not a valid commit in the engine clean repo"
    rres, rerr = _invoke_runner(runner, [git_cmd, "-C", str(clean_repo_dir), "for-each-ref", "--contains", tip_sha, "--count=1", "refs/heads/src"], env=git_env)
    if rerr is not None or rres is None or rres.returncode != 0 or not rres.stdout.strip():
        return "unreachable_tip", "tip SHA is not reachable from any fetched ref in the engine clean repo"
    return None, None


def _source_head_is_resolvable(source_repo: Path) -> bool:
    common, err, _ = _resolve_common_git_dir_pure(source_repo, reject_symlink_components=False)
    return err is None and common is not None and _resolve_head_sha_from_git_dirs(Path(common), Path(common), reject_dir_symlinks=False)[0] is not None


def extract_and_verify_worktree_tip(
    worker_path: Union[str, Path],
    *,
    state_dir: Optional[Union[str, Path]],
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
    git_cmd: str = "git",
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate worktree layout, read 40-hex HEAD without git, and verify reachability in the engine clean repo."""
    wt_git, val_err, val_detail = resolve_worktree_git_source(
        Path(worker_path), main_repo_path=main_repo_path, expected_worktree_path=expected_worktree_path
    )
    if val_err is not None or wt_git is None:
        return None, val_err or "shared_git_dir", val_detail
    if wt_git.head_sha is None:
        return None, "invalid_worktree_tip", "worktree HEAD did not resolve to a valid 40-hex commit SHA"
    roots: List[str] = []
    try:
        c_dir, c_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
            wt_git.source_repo, state_dir=state_dir, runner=runner, snapshot_roots=roots,
            git_cmd=git_cmd, include_source_head=_source_head_is_resolvable(wt_git.source_repo),
        )
        if f_err is not None or c_dir is None:
            return None, ("shared_git_dir" if wt_git.is_linked else "unreachable_worktree_tip"), f_detail
        r_err, r_detail = _verify_tip_in_clean_repo(c_dir, wt_git.head_sha, clean_home=c_home, runner=runner, git_cmd=git_cmd)
        if r_err is not None:
            return None, ("shared_git_dir" if wt_git.is_linked else "unreachable_worktree_tip"), r_detail
        return wt_git.head_sha, None, None
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)


def _scan_worktree_filesystem(
    worker_dir: Path,
) -> Tuple[Optional[Dict[str, Path]], Optional[str], Optional[str]]:
    disk_files: Dict[str, Path] = {}
    stack: List[Tuple[Path, str]] = [(worker_dir, "")]
    while stack:
        current_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return None, "worktree_unreadable", f"unable to read directory {rel_prefix or '.'}"

        for entry in entries:
            name = entry.name
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
            if rel_prefix == "" and name == ".git":
                continue
            if name.lower() == ".git":
                return None, "forbidden_git_path", f"forbidden .git path component: {rel_posix}"

            full_path = current_dir / name
            try:
                st = os.lstat(full_path)
            except OSError:
                return None, "worktree_unreadable", f"unable to stat entry: {rel_posix}"

            mode = st.st_mode
            if stat.S_ISLNK(mode):
                return None, "symlink_rejected", f"symlink rejected: {rel_posix}"
            if stat.S_ISDIR(mode):
                valid_dir, derr = _validate_git_literal_path(rel_posix)
                if derr is not None or valid_dir is None:
                    return None, derr or "invalid_path", f"invalid directory path: {rel_posix!r}"
                stack.append((full_path, rel_posix))
            elif stat.S_ISREG(mode):
                valid_file, ferr = _validate_git_literal_path(rel_posix)
                if ferr is not None or valid_file is None:
                    return None, ferr or "invalid_path", f"invalid file path: {rel_posix!r}"
                disk_files[valid_file] = full_path
            else:
                return None, "non_regular_file_rejected", f"non-regular file rejected: {rel_posix}"

    return disk_files, None, None


def _git_blob_hash(file_path: Path, expected_hex_len: int) -> Optional[str]:
    try:
        data = file_path.read_bytes()
    except OSError:
        return None
    header = f"blob {len(data)}\x00".encode("ascii")
    if expected_hex_len == 64:
        return hashlib.sha256(header + data).hexdigest()
    return hashlib.sha1(header + data).hexdigest()


def _parse_git_diff_raw_z(raw_output: str) -> Tuple[List[Tuple[str, str, str, str]], Optional[str]]:
    if not raw_output:
        return [], None
    tokens = raw_output.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2 != 0:
        return [], "malformed git diff --raw -z output"
    rows: List[Tuple[str, str, str, str]] = []
    for idx in range(0, len(tokens), 2):
        meta, path = tokens[idx], tokens[idx + 1]
        if not meta.startswith(":"):
            return [], f"unexpected git diff --raw header: {meta!r}"
        parts = meta[1:].split()
        if len(parts) < 5:
            return [], f"incomplete git diff --raw header: {meta!r}"
        rows.append((parts[0], parts[1], parts[4], path))
    return rows, None


def _parse_git_ls_tree_z(raw_output: str) -> Tuple[Dict[str, Tuple[str, str, str]], Optional[str]]:
    if not raw_output:
        return {}, None
    tokens = raw_output.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    tree: Dict[str, Tuple[str, str, str]] = {}
    for rec in tokens:
        if "\t" not in rec:
            return {}, f"malformed git ls-tree entry: {rec!r}"
        meta, path = rec.split("\t", 1)
        parts = meta.split(" ")
        if len(parts) != 3:
            return {}, f"malformed git ls-tree metadata: {meta!r}"
        mode, obj_type, obj_sha = parts
        if _normalize_git_sha(obj_sha) is None:
            return {}, f"invalid object SHA in git ls-tree: {obj_sha!r}"
        if path in tree:
            return {}, f"duplicate path in git ls-tree: {path!r}"
        tree[path] = (mode, obj_type, obj_sha.lower())
    return tree, None


def _load_and_validate_verdict_file(
    verdict_path: Path,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str], Optional[str]]:
    """Strictly read & validate read-only verdict JSON file; returns (verdict_doc, canonical_sha, err_reason, err_detail)."""
    try:
        st = os.lstat(verdict_path)
    except OSError:
        return None, None, "missing_verdict_file", "declared verdict_file does not exist"
    if stat.S_ISLNK(st.st_mode):
        return None, None, "symlink_rejected", "verdict_file must not be a symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, None, "non_regular_file_rejected", "verdict_file must be a regular file"
    try:
        raw = verdict_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, None, "invalid_verdict_file", "verdict_file is unreadable or not valid UTF-8"

    doc, json_err = _loads_json_strict(raw)
    if json_err is not None or doc is None:
        return None, None, "invalid_verdict_file", json_err or "verdict_file is not valid JSON"

    clean_v, v_reason, v_detail = _validate_strict_verdict(doc)
    if v_reason is not None or clean_v is None:
        return None, None, v_reason or "invalid_verdict_schema", v_detail

    return clean_v, _canonical_sha256(clean_v), None, None


def compute_diff_sha256(
    repo_path: Union[str, Path],
    base_sha: str,
    tip_sha: str,
    *,
    runner: Optional[RunnerFn] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    norm_base = _normalize_git_sha(base_sha)
    norm_tip = _normalize_git_sha(tip_sha)
    if norm_base is None or norm_tip is None:
        return None, None, "invalid_sha"
    res, err = _invoke_runner(
        runner,
        [
            "git",
            "-C",
            str(repo_path),
            "-c",
            "core.quotepath=off",
            "diff",
            "--no-color",
            "--no-ext-diff",
            f"{norm_base}..{norm_tip}",
        ],
        env=_clean_git_env(),
    )
    if err is not None or res is None or res.returncode != 0:
        return None, None, "diff_compute_failed"
    return hashlib.sha256(res.stdout.encode("utf-8")).hexdigest(), res.stdout, None


def _inspect_worktree_impl(
    worker_path: Union[str, Path],
    base_sha: str,
    owned_files: Sequence[str],
    *,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False,
    verdict_file: Optional[str] = None,
    expected_tip: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
    snapshot_roots: List[str],
) -> Tuple[IntakeResult, Optional[ValidatedWorktreeGit], Optional[Path], Optional[str], Optional[str]]:
    """Zero-trust inspection using pure-Python worktree validation + engine-owned clean repo (zero git in untrusted dirs)."""
    if not isinstance(worker_path, (str, Path)) or not str(worker_path).strip():
        return IntakeResult(ok=False, reason="invalid_worker_path", detail="worker_path must be non-empty", readonly=readonly), None, None, None, None

    norm_base = _normalize_git_sha(base_sha)
    if norm_base is None:
        return IntakeResult(ok=False, reason="invalid_base_sha", detail="base_sha must be a 40- or 64-hex commit SHA", readonly=readonly), None, None, None, None

    wt_git: Optional[ValidatedWorktreeGit] = None

    def _fail(
        reason: str,
        detail: str,
        *,
        tip: Optional[str] = None,
        changed: Tuple[str, ...] = (),
        vf: Optional[str] = None,
        violations: Tuple[str, ...] = (),
    ) -> Tuple[IntakeResult, Optional[ValidatedWorktreeGit], Optional[Path], Optional[str], Optional[str]]:
        return (
            IntakeResult(
                ok=False,
                reason=reason,
                detail=detail,
                base_sha=norm_base,
                tip_sha=tip,
                changed_files=changed,
                verdict_file=vf,
                readonly=readonly,
                violations=violations,
            ),
            wt_git,
            None,
            None,
            None,
        )

    norm_expected_tip: Optional[str] = None
    if expected_tip is not None:
        norm_expected_tip = _normalize_git_sha(expected_tip)
        if norm_expected_tip is None:
            return _fail("invalid_tip", "expected_tip must be a valid commit SHA")

    if isinstance(owned_files, (str, bytes)) or not isinstance(owned_files, Sequence):
        return _fail("invalid_owned_files", "owned_files must be a sequence of path patterns")

    if readonly and len(owned_files) > 0:
        return _fail("readonly_nonempty_owned_files", "read-only review nodes must declare empty owned_files")

    normalized_owned: List[str] = []
    if not readonly:
        if len(owned_files) == 0:
            return _fail("empty_owned_files", "write nodes must declare at least one owned_files pattern")
        for pat in owned_files:
            norm_pat, perr = _validate_owned_pattern(pat)
            if perr is not None or norm_pat is None:
                return _fail(perr or "invalid_owned_files", f"invalid owned_files pattern: {pat!r}")
            normalized_owned.append(norm_pat)

    norm_verdict_file: Optional[str] = None
    verdict_is_external = False
    if readonly:
        norm_verdict_file, verdict_is_external, vf_reason, vf_detail = _validate_verdict_path(
            verdict_file, state_dir=state_dir
        )
        if vf_reason is not None or norm_verdict_file is None:
            return _fail(vf_reason or "invalid_verdict_file", vf_detail or f"invalid verdict_file path: {verdict_file!r}")
    elif verdict_file is not None:
        return _fail("invalid_verdict_file", "verdict_file is only valid for read-only review nodes")

    worker_dir = Path(worker_path)
    wt_git, git_iso_reason, git_iso_detail = resolve_worktree_git_source(
        worker_dir,
        main_repo_path=main_repo_path,
        expected_worktree_path=expected_worktree_path,
    )
    if git_iso_reason is not None or wt_git is None:
        return _fail(git_iso_reason or "shared_git_dir", git_iso_detail or "worktree validation failed", violations=(git_iso_reason or "shared_git_dir",))

    if verdict_is_external and norm_verdict_file is not None and (
        _is_path_within_dir(norm_verdict_file, worker_dir)
        or os.path.realpath(norm_verdict_file) == os.path.realpath(str(worker_dir))
    ):
        return _fail("invalid_verdict_file", "external verdict_file must reside outside worker_path", vf=norm_verdict_file)

    is_linked = wt_git.is_linked
    if is_linked:
        if norm_expected_tip is None:
            return _fail("shared_git_dir", "linked worktree requires recorded tip SHA from submit/receipt", violations=("shared_git_dir",))
        if readonly and not verdict_is_external:
            return _fail("invalid_verdict_file", "linked worktree review requires external state_dir verdict_file", vf=norm_verdict_file)
        tip_sha = norm_expected_tip
    else:
        if wt_git.head_sha is None:
            return _fail("invalid_tip", "worktree HEAD did not resolve to a valid 40-hex commit SHA")
        tip_sha = wt_git.head_sha
        if readonly:
            pinned_expected = norm_expected_tip if norm_expected_tip is not None else norm_base
            if tip_sha != pinned_expected:
                return _fail("readonly_tracked_change", f"read-only review HEAD {tip_sha} differs from expected commit {pinned_expected}", tip=tip_sha, vf=norm_verdict_file)
        elif norm_expected_tip is not None and tip_sha != norm_expected_tip:
            return _fail("stale_tip", f"worktree HEAD {tip_sha} differs from expected tip {norm_expected_tip}", tip=tip_sha)

    # Fetch validated source repo into engine-owned clean bare repo (never runs git in worker/shared dir!).
    clean_repo_dir, clean_home, fetch_err, fetch_detail = _ensure_and_fetch_clean_repo(
        wt_git.source_repo,
        state_dir=state_dir,
        runner=runner,
        snapshot_roots=snapshot_roots,
        include_source_head=_source_head_is_resolvable(wt_git.source_repo),
    )
    if fetch_err is not None or clean_repo_dir is None:
        fail_code = "shared_git_dir" if is_linked else "git_error"
        return _fail(fail_code, fetch_detail or "failed to fetch source repo into engine clean repo", tip=tip_sha, violations=(fail_code,))

    reach_err, reach_detail = _verify_tip_in_clean_repo(clean_repo_dir, tip_sha, clean_home=clean_home, runner=runner)
    if reach_err is not None:
        fail_code = "shared_git_dir" if is_linked else "invalid_tip"
        return _fail(fail_code, reach_detail or "tip SHA is not reachable in engine clean repo", tip=tip_sha, violations=(fail_code,))

    git_env = _clean_git_env(clean_home)

    anc_res, anc_err = _invoke_runner(
        runner,
        ["git", "-C", str(clean_repo_dir), "merge-base", "--is-ancestor", norm_base, tip_sha],
        env=git_env,
    )
    if anc_err is not None or anc_res is None or anc_res.returncode != 0:
        return _fail("base_not_ancestor", anc_err or f"base {norm_base} is not an ancestor of tip {tip_sha}", tip=tip_sha)

    diff_raw_res, diff_raw_err = _invoke_runner(
        runner,
        ["git", "-C", str(clean_repo_dir), "-c", "core.quotepath=off", "diff", "--raw", "-z", "--no-renames", norm_base, tip_sha],
        env=git_env,
    )
    if diff_raw_err is not None or diff_raw_res is None or diff_raw_res.returncode != 0:
        return _fail("git_error", diff_raw_err or (diff_raw_res.stderr.strip() if diff_raw_res else "git diff --raw failed"), tip=tip_sha)
    committed_rows, diff_parse_err = _parse_git_diff_raw_z(diff_raw_res.stdout)
    if diff_parse_err is not None:
        return _fail("git_error", diff_parse_err, tip=tip_sha)

    ls_tree_res, ls_tree_err = _invoke_runner(
        runner,
        ["git", "-C", str(clean_repo_dir), "-c", "core.quotepath=off", "ls-tree", "-r", "-z", tip_sha],
        env=git_env,
    )
    if ls_tree_err is not None or ls_tree_res is None or ls_tree_res.returncode != 0:
        return _fail("git_error", ls_tree_err or (ls_tree_res.stderr.strip() if ls_tree_res else "git ls-tree failed"), tip=tip_sha)
    tip_tree, tree_parse_err = _parse_git_ls_tree_z(ls_tree_res.stdout)
    if tree_parse_err is not None:
        return _fail("git_error", tree_parse_err, tip=tip_sha)

    committed_paths: List[str] = []
    for _old_mode, new_mode, _status, raw_path in committed_rows:
        if _raw_path_has_forbidden_git_component(raw_path):
            return _fail("forbidden_git_path", f"committed path contains forbidden .git component: {raw_path!r}", tip=tip_sha)
        if new_mode == GIT_SYMLINK_MODE:
            return _fail("symlink_rejected", f"committed symlink rejected: {raw_path!r}", tip=tip_sha)
        if new_mode not in ALLOWED_GIT_FILE_MODES:
            return _fail("non_regular_file_rejected", f"committed non-regular git mode {new_mode} rejected: {raw_path!r}", tip=tip_sha)
        lit_p, p_err = _validate_git_literal_path(raw_path)
        if p_err is not None or lit_p is None:
            return _fail(p_err or "invalid_path", f"invalid committed path: {raw_path!r}", tip=tip_sha)
        committed_paths.append(lit_p)

    # For linked worktrees, check out a fresh detached snapshot from the engine clean repo (never scan worker_dir!).
    snap_dir: Optional[str] = None
    snap_home: Optional[str] = None
    if is_linked:
        snap_tmp_root, snap_dir, snap_home, snap_err = _create_pinned_snapshot(
            clean_repo_dir, tip_sha, base_sha=None, runner=runner
        )
        if snap_tmp_root is not None:
            snapshot_roots.append(snap_tmp_root)
        if snap_err is not None or snap_tmp_root is None or snap_dir is None or snap_home is None:
            return _fail(
                (snap_err.reason if snap_err is not None else None) or "checkout_failed",
                (snap_err.detail if snap_err is not None else None) or "failed to create fresh snapshot from engine clean repo",
            )
        fs_scan_dir = Path(snap_dir)
    else:
        idx_reason, idx_detail = _check_git_index_flags(wt_git.git_dir / "index", anchor_dir=wt_git.git_dir)
        if idx_reason is not None:
            return _fail(idx_reason, idx_detail or idx_reason, tip=tip_sha, vf=norm_verdict_file)
        fs_scan_dir = worker_dir

    disk_files, fs_reason, fs_detail = _scan_worktree_filesystem(fs_scan_dir)
    if fs_reason is not None or disk_files is None:
        return _fail(fs_reason or "worktree_unreadable", fs_detail or "filesystem scan failed", violations=(fs_reason or "worktree_unreadable",))

    for tree_path, (t_mode, t_type, t_sha) in tip_tree.items():
        if t_mode == GIT_SYMLINK_MODE:
            return _fail("symlink_rejected", f"tip tree contains symlink: {tree_path!r}", tip=tip_sha)
        if t_type != "blob" or t_mode not in ALLOWED_TREE_BLOB_MODES:
            return _fail("non_regular_file_rejected", f"tip tree contains non-regular entry {t_mode}/{t_type}: {tree_path!r}", tip=tip_sha)
        lit_tp, tp_err = _validate_git_literal_path(tree_path)
        if tp_err is not None or lit_tp is None:
            return _fail(tp_err or "invalid_path", f"invalid path in pinned tip tree: {tree_path!r}", tip=tip_sha)
        disk_path = disk_files.get(lit_tp)
        if disk_path is None:
            return _fail("readonly_tracked_change" if readonly else "dirty_worktree", f"tracked file missing on disk: {lit_tp}", tip=tip_sha, vf=norm_verdict_file)
        if _git_blob_hash(disk_path, len(t_sha)) != t_sha:
            return _fail("readonly_tracked_change" if readonly else "dirty_worktree", f"disk content diverges from pinned tip blob for {lit_tp}", tip=tip_sha, vf=norm_verdict_file)

    extra_disk_files = sorted(set(disk_files.keys()) - set(tip_tree.keys()))
    all_changed = sorted(set(committed_paths))

    for path in all_changed:
        if _is_forbidden_git_config_path(path):
            return _fail("forbidden_git_config_change", f"change to forbidden git config file rejected: {path}", tip=tip_sha, changed=tuple(all_changed))

    if readonly:
        assert norm_verdict_file is not None
        if verdict_is_external:
            if extra_disk_files:
                return _fail("readonly_unexpected_output", f"read-only review node produced unexpected files in worktree: {extra_disk_files}", tip=tip_sha, changed=tuple(all_changed), vf=norm_verdict_file)
            verdict_target = Path(norm_verdict_file)
        else:
            if set(extra_disk_files) != {norm_verdict_file}:
                if norm_verdict_file not in extra_disk_files:
                    return _fail("missing_verdict_file", f"declared verdict_file missing or tracked: {norm_verdict_file}", tip=tip_sha, vf=norm_verdict_file)
                extra = sorted(set(extra_disk_files) - {norm_verdict_file})
                return _fail("readonly_unexpected_output", f"read-only review node produced files other than verdict_file: {extra}", tip=tip_sha, changed=tuple(all_changed), vf=norm_verdict_file)
            verdict_target = fs_scan_dir / norm_verdict_file
        _vdoc, _vsha, v_reason, v_detail = _load_and_validate_verdict_file(verdict_target)
        if v_reason is not None:
            return _fail(v_reason, v_detail or "invalid verdict file", tip=tip_sha, vf=norm_verdict_file)
    else:
        out_of_scope = [p for p in all_changed if not path_within_owned_files(p, normalized_owned)]
        if out_of_scope:
            return _fail("out_of_scope_change", f"changes outside owned_files: {out_of_scope}", tip=tip_sha, changed=tuple(all_changed), violations=tuple(out_of_scope))
        if extra_disk_files:
            return _fail("dirty_worktree", f"uncommitted or ignored files present in worktree: {extra_disk_files}", tip=tip_sha, changed=tuple(all_changed))

    ret_changed = () if readonly else tuple(committed_paths)
    ret_vf = norm_verdict_file if readonly else None
    diff_sha, _diff_text, diff_err = compute_diff_sha256(clean_repo_dir, norm_base, tip_sha, runner=runner)
    if diff_err is not None or diff_sha is None:
        return _fail(diff_err or "diff_compute_failed", "failed to compute diff_sha256", tip=tip_sha, changed=ret_changed, vf=ret_vf)
    if not is_linked:
        end_tip, end_err = _resolve_head_sha_from_git_dirs(wt_git.git_dir, wt_git.common_dir, reject_dir_symlinks=False)
        if end_err is not None or end_tip != tip_sha:
            return _fail("tip_moved_during_intake", "HEAD moved during worktree inspection", tip=end_tip, changed=ret_changed, vf=ret_vf)

    return (
        IntakeResult(ok=True, base_sha=norm_base, tip_sha=tip_sha, diff_sha256=diff_sha, changed_files=ret_changed, verdict_file=ret_vf, readonly=readonly),
        wt_git, clean_repo_dir, snap_dir, snap_home,
    )


def inspect_worktree(
    worker_path: Union[str, Path],
    base_sha: str,
    owned_files: Sequence[str],
    *,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False,
    verdict_file: Optional[str] = None,
    expected_tip: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
) -> IntakeResult:
    """Zero-trust inspection of a worker's isolated worktree (Plan §8.4)."""
    snapshot_roots: List[str] = []
    try:
        intake, _wt_git, _clean_repo, _sd, _sh = _inspect_worktree_impl(
            worker_path,
            base_sha,
            owned_files,
            main_repo_path=main_repo_path,
            expected_worktree_path=expected_worktree_path,
            readonly=readonly,
            verdict_file=verdict_file,
            expected_tip=expected_tip,
            state_dir=state_dir,
            runner=runner,
            snapshot_roots=snapshot_roots,
        )
        return intake
    finally:
        for root in snapshot_roots:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 2. Strict review evidence verification (whole-line read commands + trusted audit record)
# ---------------------------------------------------------------------------


def extract_diff_changed_lines(diff_text: str) -> List[str]:
    if not isinstance(diff_text, str) or not diff_text:
        return []
    in_hunk = False
    changed: List[str] = []
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            in_hunk = False
            continue
        if raw_line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk or raw_line.startswith(("+++ ", "--- ", "\\ No newline")):
            continue
        if raw_line.startswith(("+", "-")):
            content = raw_line[1:]
            if content.strip():
                changed.append(content)
    return changed


def _command_is_allowed_read(command: str) -> bool:
    """Return True iff command invokes an allowlisted read-only file/git inspector (never echo/printf/shells/awk)."""
    if not _is_nonempty_str(command) or _SHELL_META_RE.search(command):
        return False
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False
    exe = os.path.basename(tokens[0])
    if exe == "git":
        i = 1
        subcmd: Optional[str] = None
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < len(tokens):
                i += 2
            elif tok.startswith("-"):
                i += 1
            else:
                subcmd = tok
                i += 1
                break
        if subcmd not in ALLOWED_GIT_READ_SUBCOMMANDS:
            return False
        for flag in tokens[i:]:
            flag_name = flag.split("=", 1)[0]
            if flag_name in _FORBIDDEN_GIT_READ_FLAGS:
                return False
        return True
    if exe == "sed":
        # Allow strictly `sed -n <start>[,<end>]p <file>` (no -e/-f/substitution synthesis).
        return len(tokens) == 4 and tokens[1] == "-n" and bool(_SAFE_SED_RANGE_RE.match(tokens[2])) and not tokens[3].startswith("-")
    return exe in ALLOWED_READ_EXECUTABLES


def _extract_exact_line_candidates(out_line: str) -> Tuple[str, ...]:
    cands: List[str] = [out_line]
    if out_line.startswith(("+", "-")) and not out_line.startswith(("+++ ", "--- ")):
        cands.append(out_line[1:])

    m_tab = _LINE_NUM_TAB_RE.match(out_line)
    if m_tab:
        rest = m_tab.group(1)
        cands.append(rest)
        if rest.startswith(("+", "-")) and not rest.startswith(("+++ ", "--- ")):
            cands.append(rest[1:])

    m_grep = _GREP_LINE_PREFIX_RE.match(out_line)
    if m_grep:
        rest = m_grep.group(1)
        cands.append(rest)
        if rest.startswith(("+", "-")) and not rest.startswith(("+++ ", "--- ")):
            cands.append(rest[1:])

    return tuple(cands)


def _find_read_evidence_match(
    changed_lines: Sequence[str],
    commands: Sequence[Mapping[str, Any]],
) -> Optional[str]:
    """Match whole changed diff lines against successful allowlisted read commands from trusted audit."""
    if not changed_lines:
        return None
    changed_set = set(changed_lines)
    for entry in commands:
        if not _is_strict_int(entry["exit_code"]) or entry["exit_code"] != 0:
            continue
        if not _command_is_allowed_read(entry["command"]):
            continue
        stdout = entry["stdout"]
        if not stdout:
            continue
        for out_line in stdout.splitlines():
            for cand in _extract_exact_line_candidates(out_line):
                if cand in changed_set:
                    return cand
    return None


def verify_review_evidence(
    verdict: Mapping[str, Any],
    *,
    audit_record: Mapping[str, Any],
    repo_path: Union[str, Path],
    expected_repo: str,
    expected_base: str,
    expected_tip: Optional[str] = None,
    writer_family: Optional[str] = None,
    excluded_families: Optional[Sequence[str]] = None,
    require_writer_family: bool = True,
    runner: Optional[RunnerFn] = None,
    _use_pinned_tip: bool = False,
) -> ReviewEvidenceResult:
    """Verify strict 5-key verdict paired with Workro's strict trusted audit_record."""
    if not isinstance(repo_path, (str, Path)) or not str(repo_path).strip():
        return ReviewEvidenceResult(ok=False, reason="invalid_worker_path", detail="repo_path must be a non-empty path")
    if not _is_valid_repo_name(expected_repo):
        return ReviewEvidenceResult(ok=False, reason="invalid_repo", detail="expected_repo must be canonical owner/name")
    norm_expected_repo = expected_repo.strip()
    norm_expected_base = _normalize_git_sha(expected_base)
    if norm_expected_base is None:
        return ReviewEvidenceResult(ok=False, reason="invalid_base_sha", detail="expected_base must be a valid commit SHA")

    def _fail(
        reason: str,
        detail: str,
        *,
        stale: bool = False,
        repo_val: Optional[str] = None,
        base_val: Optional[str] = None,
        tip_val: Optional[str] = None,
        diff_val: Optional[str] = None,
        rev_node: Optional[str] = None,
        sess: Optional[str] = None,
        fam: Optional[str] = None,
        model: Optional[str] = None,
    ) -> ReviewEvidenceResult:
        return ReviewEvidenceResult(
            ok=False,
            reason=reason,
            detail=detail,
            stale=stale,
            repo=norm_expected_repo if repo_val is None else (repo_val or None),
            base_sha=norm_expected_base if base_val is None else (base_val or None),
            tip_sha=tip_val,
            diff_sha256=diff_val,
            review_node=rev_node,
            session=sess,
            served_family=fam,
            served_model=model,
        )

    # 1. Strict verdict schema (exact 5 keys, zero aliases, zero self-declared trust fields).
    clean_v, v_reason, v_detail = _validate_strict_verdict(verdict)
    if v_reason is not None or clean_v is None:
        return _fail(v_reason or "invalid_verdict_schema", v_detail or "invalid verdict schema")

    # 2. Strict trusted audit_record schema (exact 8 keys, exact command keys, strict int exit_code).
    clean_audit, a_reason, a_detail = _validate_strict_audit_record(audit_record)
    if a_reason is not None or clean_audit is None:
        return _fail(a_reason or "invalid_audit_record", a_detail or "invalid audit_record")

    rev_node = clean_audit["node"]
    sess = clean_audit["session"]

    # 3. Check verdict & audit_record binding against expected repo/base/tip.
    if clean_v["repo"] != norm_expected_repo or clean_audit["repo"] != norm_expected_repo:
        return _fail("repo_mismatch", "verdict or audit_record repo does not match expected_repo", rev_node=rev_node, sess=sess)
    if clean_v["base"] != norm_expected_base or clean_audit["base"] != norm_expected_base:
        return _fail("base_mismatch", "verdict or audit_record base does not match expected_base", rev_node=rev_node, sess=sess)

    if clean_v["verdict"].lower() not in PASSING_VERDICTS:
        return _fail("review_verdict_rejected", f"review verdict is not passing: {clean_v['verdict']!r}", tip_val=clean_v["tip"], rev_node=rev_node, sess=sess)

    if _use_pinned_tip and expected_tip is not None:
        actual_tip = _normalize_git_sha(expected_tip)
        if actual_tip is None:
            return _fail("stale_tip", "invalid expected_tip", stale=True, rev_node=rev_node, sess=sess)
    else:
        actual_tip, tip_err = _read_head_commit(repo_path, runner)
        if tip_err is not None or actual_tip is None:
            return _fail("invalid_tip", tip_err or "failed to resolve current repo tip", rev_node=rev_node, sess=sess)
        if expected_tip is not None:
            norm_expected_tip = _normalize_git_sha(expected_tip)
            if norm_expected_tip is None or norm_expected_tip != actual_tip:
                return _fail("stale_tip", "repo HEAD moved away from expected_tip", stale=True, tip_val=actual_tip, rev_node=rev_node, sess=sess)
    if clean_v["tip"] != actual_tip or clean_audit["tip"] != actual_tip:
        return _fail("stale_tip", "verdict or audit_record tip is stale relative to current HEAD", stale=True, tip_val=actual_tip, rev_node=rev_node, sess=sess)

    # 4. Recompute diff_sha256 from git diff base..tip; mismatch => stale.
    actual_diff_sha, diff_text, diff_err = compute_diff_sha256(repo_path, norm_expected_base, actual_tip, runner=runner)
    if diff_err is not None or actual_diff_sha is None or diff_text is None:
        return _fail(diff_err or "diff_compute_failed", "unable to recompute diff_sha256", tip_val=actual_tip, rev_node=rev_node, sess=sess)
    if clean_v["diff_sha256"] != actual_diff_sha or clean_audit["diff_sha256"] != actual_diff_sha:
        return _fail("diff_hash_mismatch", "verdict or audit_record diff_sha256 mismatches recomputed diff", stale=True, tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess)

    # 5. Whole-line read evidence from allowlisted successful read commands in trusted audit_record.
    changed_lines = extract_diff_changed_lines(diff_text)
    matched_line = _find_read_evidence_match(changed_lines, clean_audit["commands"])
    if matched_line is None:
        return _fail("missing_read_evidence", "no whole changed diff line matched in trusted audit read command output", tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess)

    # 6. Model identity from trusted audit_record.
    served_family, served_clean, id_reason, id_detail = _validate_strict_model_identity(clean_audit["model_identity"])
    if id_reason is not None or served_family is None or served_clean is None:
        return _fail(id_reason or "invalid_model_identity", id_detail or "invalid model_identity", tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess, fam=served_family, model=served_clean)

    # 7. Cross-family enforcement vs writer family.
    if require_writer_family or writer_family is not None:
        norm_writer_fam = normalize_family(writer_family)
        if norm_writer_fam is None:
            return _fail("unknown_writer_family", "writer family must be known and valid before accepting review", tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess, fam=served_family, model=served_clean)
        disallowed: Set[str] = {norm_writer_fam}
    else:
        disallowed = set()

    if excluded_families is not None:
        if isinstance(excluded_families, (str, bytes)) or not isinstance(excluded_families, Sequence):
            return _fail("invalid_excluded_families", "excluded_families must be a sequence of family names", tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess)
        for fam in excluded_families:
            nf = normalize_family(fam)
            if nf is None:
                return _fail("invalid_excluded_families", f"invalid family in excluded_families: {fam!r}", tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess)
            disallowed.add(nf)

    if served_family in disallowed:
        return _fail("same_family_reviewer", f"reviewer family {served_family!r} is disallowed", tip_val=actual_tip, diff_val=actual_diff_sha, rev_node=rev_node, sess=sess, fam=served_family, model=served_clean)

    return ReviewEvidenceResult(
        ok=True,
        repo=norm_expected_repo,
        base_sha=norm_expected_base,
        tip_sha=actual_tip,
        diff_sha256=actual_diff_sha,
        review_node=rev_node,
        session=sess,
        served_family=served_family,
        served_model=served_clean,
        matched_line=matched_line,
    )


# ---------------------------------------------------------------------------
# 3. Pinned detached snapshot & machine rerun of trusted verify_commands (Plan §8.2, P1-3)
# ---------------------------------------------------------------------------


def _parse_policy_command(cmd: Any) -> Tuple[Optional[List[str]], Dict[str, str], Optional[str]]:
    if isinstance(cmd, str):
        stripped = cmd.strip()
        if not stripped:
            return None, {}, "empty verify command string"
        if _SHELL_META_RE.search(stripped):
            return None, {}, "shell metacharacters forbidden in verify command"
        try:
            tokens = shlex.split(stripped, posix=True)
        except ValueError:
            return None, {}, "unparseable verify command string"
    elif isinstance(cmd, Sequence) and not isinstance(cmd, bytes):
        if not cmd:
            return None, {}, "empty verify command argv"
        tokens = []
        for item in cmd:
            if not isinstance(item, str) or not item.strip() or "\x00" in item:
                return None, {}, "verify command argv must contain non-empty strings"
            tokens.append(item)
    else:
        return None, {}, "verify command must be a string or argv sequence"

    env_overrides: Dict[str, str] = {}
    idx = 0
    while idx < len(tokens):
        m = _ENV_ASSIGN_RE.match(tokens[idx])
        if not m:
            break
        env_overrides[m.group(1)] = m.group(2)
        idx += 1

    argv = tokens[idx:]
    if not argv:
        return None, {}, "verify command missing executable after env assignments"
    return argv, env_overrides, None


def _extract_trusted_verify_commands(
    repo_policy: Any,
    expected_repo: Optional[str] = None,
) -> Tuple[Optional[List[Tuple[List[str], Dict[str, str], str]]], Optional[str], Optional[str]]:
    if not isinstance(repo_policy, Mapping):
        return None, "missing_repo_policy", "trusted repo_policy mapping is required"

    entry: Mapping[str, Any] = repo_policy
    if "verify_commands" not in repo_policy and isinstance(repo_policy.get("repos"), Mapping):
        if expected_repo is None or expected_repo not in repo_policy["repos"]:
            return None, "missing_repo_policy", "repo not found in trusted repo_policy"
        sub = repo_policy["repos"][expected_repo]
        if not isinstance(sub, Mapping):
            return None, "missing_repo_policy", "malformed repo entry in trusted repo_policy"
        entry = sub

    policy_repo = entry.get("repo")
    if expected_repo is not None and policy_repo is not None:
        if not isinstance(policy_repo, str) or policy_repo.strip() != expected_repo.strip():
            return None, "policy_repo_mismatch", f"repo_policy targets {policy_repo!r}, not {expected_repo!r}"

    raw_cmds = entry.get("verify_commands")
    if not isinstance(raw_cmds, Sequence) or isinstance(raw_cmds, (str, bytes)) or len(raw_cmds) == 0:
        return None, "missing_verify_commands", "trusted repo_policy must declare non-empty verify_commands"

    parsed: List[Tuple[List[str], Dict[str, str], str]] = []
    for raw_cmd in raw_cmds:
        argv, env_ov, err = _parse_policy_command(raw_cmd)
        if err is not None or argv is None:
            return None, "invalid_verify_command", err
        display = raw_cmd.strip() if isinstance(raw_cmd, str) else " ".join(argv)
        parsed.append((argv, env_ov, display))
    return parsed, None, None


def _create_pinned_snapshot(
    clean_repo_path: Union[str, Path],
    tip_sha: str,
    *,
    base_sha: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[VerifyResult]]:
    """Create a fresh detached snapshot checkout strictly from an engine-owned clean repo."""
    tmp_root = os.path.realpath(tempfile.mkdtemp(prefix="workro-verify-"))
    checkout_dir, clean_home = os.path.join(tmp_root, "checkout"), os.path.join(tmp_root, "home")
    os.makedirs(clean_home, exist_ok=True, mode=0o700)
    git_env = _clean_git_env(clean_home)

    def _snap_fail(reason: str, detail: str, cmd: str, rc: int = -1) -> Tuple[None, None, None, VerifyResult]:
        shutil.rmtree(tmp_root, ignore_errors=True)
        return None, None, None, VerifyResult(ok=False, reason=reason, detail=detail, red_class="infra_red", failed_command=cmd, exit_code=rc)

    clone_res, clone_err = _invoke_runner(
        runner,
        ["git", "-c", "protocol.ext.allow=never", "clone", "--no-hardlinks", "--no-checkout", "--template=", "--", str(clean_repo_path), checkout_dir],
        env=git_env, timeout=timeout_s,
    )
    if clone_err is not None or clone_res is None or clone_res.returncode != 0:
        return _snap_fail("checkout_failed", clone_err or (clone_res.stderr.strip() if clone_res else "git clone failed"), "git clone", clone_res.returncode if clone_res else -1)
    shutil.rmtree(os.path.join(checkout_dir, ".git", "hooks"), ignore_errors=True)

    co_res, co_err = _invoke_runner(
        runner,
        ["git", "-C", checkout_dir, "-c", "core.symlinks=false", "checkout", "--detach", tip_sha],
        env=git_env, timeout=timeout_s,
    )
    if co_err is not None or co_res is None or co_res.returncode != 0:
        return _snap_fail("checkout_failed", co_err or (co_res.stderr.strip() if co_res else "git checkout failed"), "git checkout", co_res.returncode if co_res else -1)

    head_res, head_err = _invoke_runner(runner, ["git", "-C", checkout_dir, "rev-parse", "--verify", "HEAD^{commit}"], env=git_env, timeout=timeout_s)
    checked_tip = _normalize_git_sha(head_res.stdout.strip()) if (head_err is None and head_res is not None and head_res.returncode == 0) else None
    if checked_tip != tip_sha:
        return _snap_fail("checkout_failed", head_err or f"clean checkout HEAD {checked_tip!r} != expected tip {tip_sha!r}", "git rev-parse", 1)

    if base_sha is not None:
        anc_res, anc_err = _invoke_runner(runner, ["git", "-C", checkout_dir, "merge-base", "--is-ancestor", base_sha, tip_sha], env=git_env, timeout=timeout_s)
        if anc_err is not None or anc_res is None or anc_res.returncode != 0:
            return _snap_fail("base_not_ancestor", anc_err or "base is not ancestor of tip in pinned snapshot", "git merge-base", anc_res.returncode if anc_res else -1)

    return tmp_root, checkout_dir, clean_home, None


def _execute_verify_commands_in_checkout(
    checkout_dir: str,
    clean_home: str,
    parsed_cmds: Sequence[Tuple[List[str], Dict[str, str], str]],
    *,
    runner: Optional[RunnerFn],
    timeout_s: float,
) -> VerifyResult:
    ran: List[str] = []
    for argv, env_ov, display in parsed_cmds:
        ran.append(display)
        cmd_env = _safe_verify_env(env_ov, clean_home)
        res, err = _invoke_runner(runner, argv, cwd=checkout_dir, env=cmd_env, timeout=timeout_s)
        if err is not None or res is None:
            red = classify_failure({"step": display, "exit_reason": err or "runner unavailable"})
            return VerifyResult(
                ok=False,
                reason=red,
                detail=err or "verify command execution failed",
                red_class=red,
                failed_command=display,
                exit_code=-1,
                commands_run=tuple(ran),
            )
        if res.returncode != 0:
            combined_err = "\n".join(p for p in (res.stderr.strip(), res.stdout.strip()) if p)
            summary = {"step": display, "exit_reason": combined_err or f"exit_code={res.returncode}"}
            red = classify_failure(summary)
            if red not in VALID_RED_CLASSES:
                red = "test_red"
            return VerifyResult(
                ok=False,
                reason=red,
                detail=f"verify command exited {res.returncode}",
                red_class=red,
                failed_command=display,
                exit_code=res.returncode,
                commands_run=tuple(ran),
            )
    return VerifyResult(ok=True, commands_run=tuple(ran))


def run_verify_commands(
    source_repo_path: Union[str, Path],
    tip_sha: str,
    repo_policy: Mapping[str, Any],
    *,
    expected_repo: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S,
) -> VerifyResult:
    norm_tip = _normalize_git_sha(tip_sha)
    if norm_tip is None:
        return VerifyResult(ok=False, reason="invalid_tip", detail="tip_sha must be a valid commit SHA")
    parsed_cmds, pol_reason, pol_detail = _extract_trusted_verify_commands(repo_policy, expected_repo=expected_repo)
    if pol_reason is not None or parsed_cmds is None:
        return VerifyResult(ok=False, reason=pol_reason, detail=pol_detail)
    clean_roots: List[str] = []
    try:
        clean_dir, _, fetch_err, fetch_detail = _ensure_and_fetch_clean_repo(
            Path(source_repo_path), state_dir=None, runner=runner, snapshot_roots=clean_roots,
            include_source_head=_source_head_is_resolvable(Path(source_repo_path)),
        )
        if fetch_err is not None or clean_dir is None:
            return VerifyResult(ok=False, reason="checkout_failed", detail=fetch_detail or "git fetch failed", red_class="infra_red", failed_command="git fetch", exit_code=-1)
        tmp_root, checkout_dir, clean_home, snap_err = _create_pinned_snapshot(clean_dir, norm_tip, runner=runner, timeout_s=timeout_s)
        if tmp_root is not None:
            clean_roots.append(tmp_root)
        if snap_err is not None or checkout_dir is None or clean_home is None:
            return snap_err or VerifyResult(ok=False, reason="checkout_failed", detail="snapshot creation failed", red_class="infra_red")
        return _execute_verify_commands_in_checkout(checkout_dir, clean_home, parsed_cmds, runner=runner, timeout_s=timeout_s)
    finally:
        for root in clean_roots:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3b. Accept guard for non-local writer lanes (runs on a driver-fetched scratch snapshot)
# ---------------------------------------------------------------------------

REMOTE_ACCEPT_REASONS = frozenset({
    "ok", "invalid_sha", "base_mismatch", "scratch_unavailable", "tip_mismatch", "base_not_ancestor",
    "base_unavailable", "diff_compute_failed", "empty_diff", "missing_allowed_files", "out_of_scope_file",
    "diff_sha_mismatch", "missing_verify_commands", "verify_command_invalid", "verify_launch_failed",
    "verify_failed", "verify_timeout", "invalid_timeout", "ledger_write_failed", "decision_write_failed",
    "invalid_repo", "invalid_branch", "already_accepted",
})
REMOTE_ACCEPT_DECISION_KEYS = (
    "accepted", "reason", "base_sha", "tip_sha", "diff_sha256", "diff_sha256_compared", "changed_files",
    "out_of_scope_files", "verify_commands_run", "verify_exit_code", "verify_output_bytes",
)
REMOTE_VERIFY_OUTPUT_CAP_BYTES = 256 * 1024
# Command-prefix env overrides are allowed as on the local verify path, except keys that redirect HOME,
# shell startup, the dynamic loader, git, or credentials.
_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_KEYS = frozenset({"HOME", "USERPROFILE", "BASH_ENV", "ENV", "IFS", "PYTHONSTARTUP"})
_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_PREFIXES = ("GIT_", "SSH_", "GH_", "GITHUB_", "LD_", "DYLD_")
REMOTE_ACCEPT_EVENT_KEYS = frozenset({
    "type", "timestamp", "node", "node_type", "repo", "reason", "status", "state", "attempt", "fence", "commit", "sha", "diff_sha256",
})


@dataclass(frozen=True)
class RemoteAcceptResult:
    """Closed-set decision of the remote writer accept guard; ``verify_output`` never reaches the ledger."""

    accepted: bool
    reason: str
    decision: Dict[str, Any]
    verify_output: bytes = b""


def _remote_decision(reason: str, **fields: Any) -> RemoteAcceptResult:
    assert reason in REMOTE_ACCEPT_REASONS
    out = fields.pop("verify_output", b"")
    doc: Dict[str, Any] = {k: None for k in REMOTE_ACCEPT_DECISION_KEYS}
    doc.update({"diff_sha256_compared": False, "changed_files": 0, "out_of_scope_files": 0, "verify_commands_run": 0, "verify_output_bytes": len(out)})
    doc.update(fields)
    doc.update(accepted=reason == "ok", reason=reason)
    return RemoteAcceptResult(accepted=reason == "ok", reason=reason, decision=doc, verify_output=out)


def run_isolated_capped(
    argv: Sequence[str], *, cwd: str, env: Mapping[str, str], timeout_s: float, cap_bytes: int = REMOTE_VERIFY_OUTPUT_CAP_BYTES,
) -> Tuple[Optional[int], bool, bytes]:
    """Run untrusted argv in its own process group; return (rc or None on launch failure, timed_out, capped output).

    Output is read with non-blocking ``os.read`` in this thread, so a descendant that keeps the pipe open (even
    after ``setsid``) cannot stretch the call past ``timeout_s``: an open pipe at the deadline is a timeout, as with
    ``subprocess.run(timeout=...)`` on the local verify path.
    """
    import selectors
    import signal

    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, False, b""
    assert proc.stdout is not None
    deadline = time.monotonic() + max(0.0, timeout_s)
    buf, timed_out, fd = bytearray(), False, proc.stdout.fileno()
    sel = selectors.DefaultSelector()
    try:
        os.set_blocking(fd, False)
        sel.register(fd, selectors.EVENT_READ)
        eof = False
        while not eof:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            if not sel.select(min(rem, 0.5)):
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                eof = True
            elif len(buf) < cap_bytes:
                buf.extend(chunk[: cap_bytes - len(buf)])
        if not timed_out:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
    except OSError:
        timed_out = True
    finally:
        sel.close()
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10.0)
        with contextlib.suppress(OSError, ValueError):
            proc.stdout.close()
    return (None if timed_out else proc.returncode), timed_out, bytes(buf)


def guard_remote_snapshot(
    scratch_repo: str,
    *,
    base_sha: str,
    tip_sha: str,
    allowed_files: Sequence[str],
    verify_commands: Sequence[Any],
    env: Mapping[str, str],
    timeout_s: float,
    git_cmd: str = "git",
    recorded_diff_sha256: Optional[str] = None,
    recorded_by_driver: bool = False,
    git_runner: Optional[RunnerFn] = None,
    output_cap_bytes: int = REMOTE_VERIFY_OUTPUT_CAP_BYTES,
) -> RemoteAcceptResult:
    """Guard a remote writer's receipt SHA using only objects fetched into ``scratch_repo`` by the driver.

    Never consumes a file list or diff hash reported by the remote side; any failure is a closed-set refusal.
    """
    base, tip = _normalize_git_sha(base_sha), _normalize_git_sha(tip_sha)
    if base is None or tip is None:
        return _remote_decision("invalid_sha")
    fields: Dict[str, Any] = {"base_sha": base, "tip_sha": tip}
    deadline = time.monotonic() + max(0.0, timeout_s)

    def _git(*args: str) -> Optional[CommandResult]:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        res, err = _invoke_runner(git_runner, [git_cmd, "-C", scratch_repo, "-c", f"core.hooksPath={os.devnull}", *args],
                                  cwd=scratch_repo, env=env, timeout=min(rem, DEFAULT_CMD_TIMEOUT_S))
        return None if err is not None else res

    head = _git("rev-parse", "--verify", "HEAD^{commit}")
    if head is None or head.returncode != 0 or _normalize_git_sha(head.stdout.strip()) != tip:
        return _remote_decision("tip_mismatch", **fields)
    anc = _git("merge-base", "--is-ancestor", base, tip)
    if anc is None:
        return _remote_decision("base_unavailable", **fields)
    if anc.returncode != 0:
        # The scratch holds the receipt SHA's full history, so a base it lacks cannot be an ancestor.
        has_base = _git("cat-file", "-e", f"{base}^{{commit}}")
        if has_base is None or (anc.returncode != 1 and has_base.returncode == 0):
            return _remote_decision("base_unavailable", **fields)
        return _remote_decision("base_not_ancestor", **fields)
    names = _git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, tip)
    if names is None or names.returncode != 0:
        return _remote_decision("diff_compute_failed", **fields)
    paths = [p for p in names.stdout.split("\x00") if p]
    diff = _git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{base}..{tip}")
    if diff is None or diff.returncode != 0:
        return _remote_decision("diff_compute_failed", **fields)
    fields.update(diff_sha256=hashlib.sha256(diff.stdout.encode("utf-8")).hexdigest(), changed_files=len(paths))
    if not paths:
        return _remote_decision("empty_diff", **fields)
    allowed = [a for a in allowed_files if isinstance(a, str) and a.strip()]
    if not allowed:
        return _remote_decision("missing_allowed_files", **fields)
    outside = sum(1 for p in paths if not path_within_owned_files(p, allowed))
    fields["out_of_scope_files"] = outside
    if outside:
        return _remote_decision("out_of_scope_file", **fields)
    if recorded_by_driver and recorded_diff_sha256 is not None:
        fields["diff_sha256_compared"] = True
        if _normalize_sha256(recorded_diff_sha256) != fields["diff_sha256"]:
            return _remote_decision("diff_sha_mismatch", **fields)
    if not verify_commands:
        return _remote_decision("missing_verify_commands", **fields)
    parsed: List[Tuple[List[str], Dict[str, str]]] = []
    for raw in verify_commands:
        argv, env_ov, err = _parse_policy_command(raw)
        if err is not None or argv is None or any(
            k in _REMOTE_VERIFY_FORBIDDEN_OVERRIDE_KEYS or k.startswith(_REMOTE_VERIFY_FORBIDDEN_OVERRIDE_PREFIXES) for k in env_ov
        ):
            return _remote_decision("verify_command_invalid", **fields)
        parsed.append((argv, env_ov))
    out = b""
    for idx, (argv, env_ov) in enumerate(parsed, 1):
        rem = deadline - time.monotonic()
        if rem <= 0:
            return _remote_decision("verify_timeout", verify_commands_run=idx - 1, verify_output=out, **fields)
        rc, timed_out, chunk = run_isolated_capped(argv, cwd=scratch_repo, env={**env, **env_ov}, timeout_s=rem,
                                                   cap_bytes=max(0, output_cap_bytes - len(out)))
        out += chunk
        if timed_out:
            return _remote_decision("verify_timeout", verify_commands_run=idx, verify_output=out, **fields)
        if rc is None:
            return _remote_decision("verify_launch_failed", verify_commands_run=idx, verify_output=out, **fields)
        if rc != 0:
            return _remote_decision("verify_failed", verify_commands_run=idx, verify_exit_code=rc, verify_output=out, **fields)
    return _remote_decision("ok", verify_commands_run=len(parsed), verify_exit_code=0, verify_output=out, **fields)


def record_remote_accept_decision(
    ledger: Ledger, *, node: str, repo: Optional[str], attempt: Any, fence: Any, result: RemoteAcceptResult, timestamp: float,
) -> Optional[Dict[str, Any]]:
    """Append the guard decision as accept/reject with fixed fields only (never branch-controlled text).

    Same field convention as the local accept path: ``commit`` = base, ``sha`` = tip. ``state`` carries the
    driver-computed scope file count as ``scope_files=<n>``. An accept is written only with exactly
    ``REMOTE_ACCEPT_EVENT_KEYS``; returns None when nothing was appended (callers must then fail closed).
    """
    if result.reason not in REMOTE_ACCEPT_REASONS or result.accepted != (result.reason == "ok"):
        return None
    d = result.decision
    kw: Dict[str, Any] = {"node": node, "node_type": "implement", "repo": repo, "reason": f"remote_accept_{result.reason}",
                          "attempt": attempt, "fence": fence}
    for key, src in (("commit", "base_sha"), ("sha", "tip_sha"), ("diff_sha256", "diff_sha256")):
        if isinstance(d.get(src), str):
            kw[key] = d[src]
    if not result.accepted:
        return _record_reject(ledger, timestamp=timestamp, status="rejected", **kw)
    scope = d.get("changed_files")
    try:
        ev = _build_whitelisted_event("accept", timestamp=timestamp, status="accepted", **kw)
        if not (_is_strict_int(scope) and scope >= 1):
            return None
        ev["state"] = f"scope_files={scope}"
        validate_event(ev)
        if set(ev) != REMOTE_ACCEPT_EVENT_KEYS:
            return None
        ledger.append(ev)
        return ev
    except (LedgerError, OSError):
        return None


def find_remote_accept(events: Sequence[Mapping[str, Any]], *, node: str, repo: str, base_sha: str, tip_sha: str) -> Optional[Mapping[str, Any]]:
    """Return the node's latest accept/reject/submit if it is a remote guard accept bound to (repo, base, tip)
    with exactly ``REMOTE_ACCEPT_EVENT_KEYS``, else None."""
    latest: Optional[Mapping[str, Any]] = None
    for ev in events:
        if ev.get("node") == node and ev.get("type") in ("accept", "reject", "submit") and ev.get("node_type") != "review":
            latest = ev
    if latest is None or latest.get("type") != "accept" or latest.get("reason") != "remote_accept_ok":
        return None
    if set(latest) != REMOTE_ACCEPT_EVENT_KEYS or latest.get("repo") != repo:
        return None
    if _normalize_git_sha(latest.get("commit")) != base_sha or _normalize_git_sha(latest.get("sha")) != tip_sha:
        return None
    return latest


def _prior_pr_outcome(prior_pr: Mapping[str, Any], repo: str) -> "OpenPRResult":
    """A pr_opened row already binds this node, repo and tip: refuse, never create a second PR."""
    return OpenPRResult(ok=False, reason="pr_already_opened", detail="a pull request for this tip is already recorded", ledger_event=dict(prior_pr))


def find_remote_pr_opened(events: Sequence[Mapping[str, Any]], *, after: int, node: str, repo: str, tip_sha: str) -> Optional[Mapping[str, Any]]:
    """Return a ``pr_opened`` row after index ``after`` bound to (node, repo, tip) with a pr_number >= 1, else None."""
    for ev in events[after + 1:]:
        if (ev.get("type") == "pr_opened" and ev.get("node") == node and ev.get("repo") == repo
                and _normalize_git_sha(ev.get("sha")) == tip_sha and _is_strict_int(ev.get("pr_number")) and ev["pr_number"] >= 1):
            return ev
    return None


# ---------------------------------------------------------------------------
# 4. Ledger helpers, strict writer identity, and single-decision acceptance
# ---------------------------------------------------------------------------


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


def _resolve_trusted_writer_actual_family(
    *,
    ledger: Ledger,
    node: str,
    repo: str,
    graph: Optional[str] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
    writer_actual: Optional[Mapping[str, Any]],
    writer_family: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Resolve writer's trusted actual (family, model) strictly from writer_actual and/or latest matching ledger receipt.

    Enforces exact 2-key writer_actual {family, served_model} and checks BOTH family and model
    (and single-family agent) on ledger receipts (rejecting e.g. family='anthropic' vs model='gpt-5.4'
    even when writer_actual is None).
    """
    actual_from_record: Optional[str] = None
    model_from_record: Optional[str] = None
    if writer_actual is not None:
        key_err = _check_exact_keys(writer_actual, WRITER_ACTUAL_EXACT_KEYS, "writer_actual")
        if key_err is not None:
            return None, None, "missing_writer_actual_identity", key_err
        raw_fam = writer_actual["family"]
        raw_model = writer_actual["served_model"]
        if not _is_clean_str(raw_fam) or not _is_clean_str(raw_model):
            return None, None, "missing_writer_actual_identity", "writer_actual requires clean family and served_model strings"
        explicit_fam = normalize_family(raw_fam)
        inferred_fam = infer_family_from_model(raw_model)
        if explicit_fam is None or inferred_fam is None:
            return None, None, "missing_writer_actual_identity", "writer_actual requires valid family and recognizable served_model"
        if explicit_fam != inferred_fam:
            return None, None, "contradictory_writer_family", f"writer_actual family {explicit_fam!r} conflicts with served_model {raw_model!r}"
        actual_from_record = explicit_fam
        model_from_record = raw_model

    events, read_reason, read_detail = _safe_read_ledger_events(ledger)
    if read_reason is not None or events is None:
        return None, None, read_reason or "corrupt_ledger", read_detail

    latest_receipt: Optional[Mapping[str, Any]] = None
    for ev in events:
        if ev.get("type") != "receipt" or ev.get("node") != node:
            continue
        if graph is not None and ev.get("graph") is not None and ev.get("graph") != graph:
            continue
        if ev.get("repo") is not None and ev.get("repo") != repo:
            continue
        if attempt is not None and ev.get("attempt") is not None and ev.get("attempt") != attempt:
            continue
        if fence is not None and ev.get("fence") is not None and ev.get("fence") != fence:
            continue
        latest_receipt = ev

    actual_from_ledger: Optional[str] = None
    model_from_ledger: Optional[str] = None
    if latest_receipt is not None:
        has_fam = "family" in latest_receipt
        has_model = "model" in latest_receipt
        rfam: Optional[str] = None
        rmodel_fam: Optional[str] = None
        if has_fam:
            rfam = normalize_family(latest_receipt.get("family"))
            if rfam is None:
                return None, None, "missing_writer_actual_identity", "ledger receipt contains unrecognized family"
        if has_model:
            raw_rm = latest_receipt.get("model")
            rmodel_fam = infer_family_from_model(raw_rm)
            if rmodel_fam is None:
                return None, None, "missing_writer_actual_identity", f"ledger receipt contains unrecognized model {raw_rm!r}"
            if isinstance(raw_rm, str) and raw_rm.strip():
                model_from_ledger = raw_rm.strip()
        if rfam is not None and rmodel_fam is not None and rfam != rmodel_fam:
            return (
                None,
                None,
                "contradictory_writer_family",
                f"ledger receipt family {rfam!r} conflicts with model family {rmodel_fam!r}",
            )
        actual_from_ledger = rfam or rmodel_fam
        if "agent" in latest_receipt and actual_from_ledger is not None:
            raw_agent = latest_receipt.get("agent")
            if isinstance(raw_agent, str):
                agent_fam = _SINGLE_FAMILY_AGENTS.get(raw_agent.strip().lower())
                if agent_fam is not None and agent_fam != actual_from_ledger:
                    return (
                        None,
                        None,
                        "contradictory_writer_family",
                        f"ledger receipt agent {raw_agent!r} conflicts with family {actual_from_ledger!r}",
                    )

    if actual_from_record is not None and actual_from_ledger is not None and actual_from_record != actual_from_ledger:
        return None, None, "contradictory_writer_family", "writer_actual disagrees with ledger receipt family"

    trusted_family = actual_from_record or actual_from_ledger
    trusted_model = model_from_record or model_from_ledger
    if trusted_family is None:
        return None, None, "missing_writer_actual_identity", "missing trusted writer actual identity (writer_actual or ledger receipt required)"

    if writer_family is not None:
        norm_wf = normalize_family(writer_family)
        if norm_wf is None or norm_wf != trusted_family:
            return None, None, "contradictory_writer_family", "writer_family disagrees with trusted writer actual identity"

    return trusted_family, trusted_model, None, None


def _has_bound_reviewer_intake_proof(
    events: Sequence[Mapping[str, Any]],
    *,
    review_node: str,
    repo: str,
    base_sha: str,
    tip_sha: str,
    diff_sha256: str,
    verdict_sha256: str,
    served_family: str,
    served_model: str,
) -> bool:
    """Return True iff the latest ledger review decision for (node, repo, base, tip) is a bound accept matching verdict_sha256."""
    expected_ref = f"verdict:{verdict_sha256}"
    latest_ev: Optional[Mapping[str, Any]] = None
    for ev in events:
        if ev.get("type") not in ("accept", "reject"):
            continue
        if ev.get("node_type") != "review":
            continue
        if ev.get("node") != review_node:
            continue
        if ev.get("repo") != repo:
            continue
        if _normalize_git_sha(ev.get("commit")) != base_sha:
            continue
        if _normalize_git_sha(ev.get("sha")) != tip_sha:
            continue
        latest_ev = ev

    if latest_ev is None or latest_ev.get("type") != "accept":
        return False
    if _normalize_sha256(latest_ev.get("diff_sha256")) != diff_sha256:
        return False
    if latest_ev.get("sample_ref") != expected_ref:
        return False
    if normalize_family(latest_ev.get("family")) != served_family:
        return False
    ev_model = latest_ev.get("model")
    if not isinstance(ev_model, str) or ev_model.strip() != served_model:
        return False
    return True


def _has_bound_accept_record(
    events: Sequence[Mapping[str, Any]],
    *,
    repo: str,
    node: str,
    tip_sha: str,
    diff_sha256: Optional[str] = None,
) -> bool:
    for ev in events:
        if ev.get("type") != "accept":
            continue
        if ev.get("node_type") == "review":
            continue
        if ev.get("repo") != repo:
            continue
        if ev.get("node") != node:
            continue
        if _normalize_git_sha(ev.get("sha")) != tip_sha:
            continue
        ev_diff = _normalize_sha256(ev.get("diff_sha256"))
        if ev_diff is None:
            continue
        if diff_sha256 is not None and ev_diff != diff_sha256:
            continue
        return True
    return False


def accept_worker_result(
    *,
    ledger: Ledger,
    worker_path: Union[str, Path],
    repo: str,
    base_sha: str,
    owned_files: Sequence[str],
    node: str,
    repo_policy: Optional[Mapping[str, Any]] = None,
    review_nodes: Optional[Sequence[str]] = None,
    expected_verdict_digests: Optional[Mapping[str, str]] = None,
    reviews: Optional[Sequence[Mapping[str, Any]]] = None,
    verdict: Optional[Mapping[str, Any]] = None,
    writer_family: Optional[str] = None,
    writer_actual: Optional[Mapping[str, Any]] = None,
    excluded_families: Optional[Sequence[str]] = None,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False,
    verdict_file: Optional[str] = None,
    expected_tip: Optional[str] = None,
    risk: str = "normal",
    graph: Optional[str] = None,
    feature: Optional[str] = None,
    node_type: Optional[str] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
    routing: Optional[Mapping[str, Any]] = None,
    worker_report: Optional[Mapping[str, Any]] = None,
    audit_capture: Optional[Mapping[str, Any]] = None,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
) -> AcceptResult:
    """Gather immutable bound evidence from Workro's store + pinned snapshot, then make one fail-closed decision.

    - Read-only review nodes: require verdict_file (exact 5-key schema) + Workro-captured audit
      record in Workro's store; write accepted review (with full verdict_sha256) to store + ledger.
    - Write nodes: NEVER trust inline verdict/reviews; read already-accepted review verdicts and
      trusted audit records solely from Workro's own store via review_nodes, compare full verdict
      and audit digests against store + ledger, verify on a pinned detached snapshot, and re-read
      worktree HEAD under ledger lock right before appending 'accept'.
    """
    snapshot_roots: List[str] = []
    try:
        return _accept_worker_result_impl(
            ledger=ledger,
            worker_path=worker_path,
            repo=repo,
            base_sha=base_sha,
            owned_files=owned_files,
            node=node,
            repo_policy=repo_policy,
            review_nodes=review_nodes,
            expected_verdict_digests=expected_verdict_digests,
            reviews=reviews,
            verdict=verdict,
            writer_family=writer_family,
            writer_actual=writer_actual,
            excluded_families=excluded_families,
            main_repo_path=main_repo_path,
            expected_worktree_path=expected_worktree_path,
            readonly=readonly,
            verdict_file=verdict_file,
            expected_tip=expected_tip,
            risk=risk,
            graph=graph,
            feature=feature,
            node_type=node_type,
            attempt=attempt,
            fence=fence,
            routing=routing,
            worker_report=worker_report,
            audit_capture=audit_capture,
            runner=runner,
            now=now,
            snapshot_roots=snapshot_roots,
        )
    finally:
        for root in snapshot_roots:
            shutil.rmtree(root, ignore_errors=True)


def _accept_worker_result_impl(
    *,
    ledger: Ledger,
    worker_path: Union[str, Path],
    repo: str,
    base_sha: str,
    owned_files: Sequence[str],
    node: str,
    repo_policy: Optional[Mapping[str, Any]] = None,
    review_nodes: Optional[Sequence[str]] = None,
    expected_verdict_digests: Optional[Mapping[str, str]] = None,
    reviews: Optional[Sequence[Mapping[str, Any]]] = None,
    verdict: Optional[Mapping[str, Any]] = None,
    writer_family: Optional[str] = None,
    writer_actual: Optional[Mapping[str, Any]] = None,
    excluded_families: Optional[Sequence[str]] = None,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False,
    verdict_file: Optional[str] = None,
    expected_tip: Optional[str] = None,
    risk: str = "normal",
    graph: Optional[str] = None,
    feature: Optional[str] = None,
    node_type: Optional[str] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
    routing: Optional[Mapping[str, Any]] = None,
    worker_report: Optional[Mapping[str, Any]] = None,
    audit_capture: Optional[Mapping[str, Any]] = None,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
    snapshot_roots: List[str],
) -> AcceptResult:
    del worker_report  # Never trust worker self-reports (Plan §8.2, W-13).

    if not isinstance(ledger, Ledger):
        return AcceptResult(ok=False, reason="invalid_ledger", detail="ledger must be a workro.ledger.Ledger instance")

    ts, now_err = _resolve_now_safe(now)
    if now_err is not None or ts is None:
        ev = _record_reject(ledger, reason="invalid_timestamp", timestamp=time.time())
        return AcceptResult(ok=False, reason="invalid_timestamp", detail=now_err, event_type="reject", ledger_event=ev)

    def _reject_early(reason: str, detail: Optional[str], **kw: Any) -> AcceptResult:
        ev = _record_reject(ledger, reason=reason, timestamp=ts, **kw)
        return AcceptResult(ok=False, reason=reason, detail=detail, event_type="reject", ledger_event=ev)

    eff_node_type = node_type if node_type is not None else ("review" if readonly else "implement")
    if not isinstance(eff_node_type, str) or eff_node_type not in VALID_NODE_TYPES:
        return _reject_early("invalid_node_type", f"invalid node_type: {eff_node_type!r}")
    if not _is_nonempty_str(node) or _has_control_chars(node):
        return _reject_early("invalid_node", "node id must be non-empty", repo=repo if _is_valid_repo_name(repo) else None)
    clean_node = node.strip()
    if not _is_valid_repo_name(repo):
        return _reject_early("invalid_repo", "repo must be canonical owner/name", node=clean_node, graph=graph)
    norm_repo = repo.strip()
    norm_base = _normalize_git_sha(base_sha)
    if norm_base is None:
        return _reject_early("invalid_base_sha", "base_sha must be a valid commit SHA", node=clean_node, graph=graph, repo=norm_repo)
    if not isinstance(risk, str) or risk not in VALID_RISK_LEVELS:
        return _reject_early("invalid_risk", f"invalid risk tier: {risk!r}", node=clean_node, graph=graph, repo=norm_repo)
    if attempt is not None and (not _is_strict_int(attempt) or attempt < 1):
        return _reject_early("invalid_attempt", "attempt must be strict int >= 1", node=clean_node, graph=graph, repo=norm_repo)
    if fence is not None and (not _is_strict_int(fence) or fence < 1):
        return _reject_early("invalid_fence", "fence must be strict int >= 1", node=clean_node, graph=graph, repo=norm_repo)

    # Gate 1: Zero-trust worktree intake via pure-Python validation + engine-owned clean repo.
    intake, wt_git, clean_repo_dir, linked_snap_dir, linked_clean_home = _inspect_worktree_impl(
        worker_path,
        norm_base,
        owned_files,
        main_repo_path=main_repo_path,
        expected_worktree_path=expected_worktree_path,
        readonly=readonly,
        verdict_file=verdict_file,
        expected_tip=expected_tip,
        state_dir=ledger.state_dir,
        runner=runner,
        snapshot_roots=snapshot_roots,
    )

    def _reject(
        reason: str,
        detail: Optional[str],
        *,
        status: str = "rejected",
        exit_code: Optional[int] = None,
        family: Optional[str] = None,
        model: Optional[str] = None,
        rev_results: Tuple[ReviewEvidenceResult, ...] = (),
        verify_res: Optional[VerifyResult] = None,
    ) -> AcceptResult:
        ev = _record_reject(
            ledger,
            reason=reason,
            timestamp=ts,
            node=clean_node,
            graph=graph,
            repo=norm_repo,
            node_type=eff_node_type,
            risk=risk,
            feature=feature,
            commit=norm_base,
            sha=intake.tip_sha,
            diff_sha256=intake.diff_sha256,
            exit_code=exit_code,
            status=status,
            attempt=attempt,
            fence=fence,
            family=family,
            model=model,
            routing=routing,
        )
        return AcceptResult(
            ok=False,
            reason=reason,
            detail=detail,
            event_type="reject",
            intake=intake,
            reviews=rev_results,
            verify=verify_res,
            ledger_event=ev,
        )

    if not intake.ok or intake.tip_sha is None or intake.diff_sha256 is None or wt_git is None or clean_repo_dir is None:
        return _reject(intake.reason or "intake_failed", intake.detail)

    pinned_tip = intake.tip_sha
    is_linked = wt_git.is_linked

    def _reverify_tip_before_ledger_write() -> Tuple[Optional[str], Optional[str]]:
        if is_linked:
            c_dir, c_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
                wt_git.source_repo,
                state_dir=ledger.state_dir,
                runner=runner,
                snapshot_roots=snapshot_roots,
                include_source_head=_source_head_is_resolvable(wt_git.source_repo),
            )
            if f_err is not None or c_dir is None:
                return "shared_git_dir", f_detail or "failed to re-fetch registered repo into engine clean repo"
            r_err, r_detail = _verify_tip_in_clean_repo(c_dir, pinned_tip, clean_home=c_home, runner=runner)
            if r_err is not None:
                return "shared_git_dir", r_detail
            return None, None
        final_tip, final_err = _resolve_head_sha_from_git_dirs(wt_git.git_dir, wt_git.common_dir, reject_dir_symlinks=False)
        if final_err is not None or final_tip != pinned_tip:
            return "tip_moved_during_accept", f"worktree HEAD moved to {final_tip!r} during acceptance of pinned tip {pinned_tip}"
        return None, None

    # Read-only review node: load strict verdict_file + Workro-captured audit record, store accepted review + ledger accept.
    if readonly:
        assert intake.verdict_file is not None
        if verdict is not None or reviews is not None:
            return _reject("inline_verdict_forbidden", "read-only review intake reads verdict strictly from verdict_file, never inline")

        verdict_target = (
            Path(intake.verdict_file)
            if os.path.isabs(intake.verdict_file)
            else Path(worker_path) / intake.verdict_file
        )
        vdoc, vsha, v_reason, v_detail = _load_and_validate_verdict_file(verdict_target)
        if v_reason is not None or vdoc is None or vsha is None:
            return _reject(v_reason or "invalid_verdict_file", v_detail)

        rev_repo_path: Union[str, Path] = clean_repo_dir

        audit_doc, audit_sha, a_reason, a_detail = _load_trusted_audit_record(ledger, clean_node)
        if audit_capture is not None and (
            a_reason == "missing_audit_record"
            or (
                audit_doc is not None
                and audit_doc["tip"] != pinned_tip
                and audit_doc["session"] != audit_capture.get("session")
            )
        ):
            if not isinstance(audit_capture, Mapping):
                return _reject("invalid_audit_record", "audit_capture must be a mapping")
            cap = capture_review_audit(
                ledger=ledger,
                node=clean_node,
                session=audit_capture.get("session", ""),
                repo=norm_repo,
                base_sha=norm_base,
                tip_sha=pinned_tip,
                diff_sha256=intake.diff_sha256,
                audit_argv=audit_capture.get("audit_argv"),
                repo_path=rev_repo_path if audit_capture.get("audit_argv") is None else None,
                requested_model=audit_capture.get("requested_model"),
                served_model=audit_capture.get("served_model"),
                swapped=audit_capture.get("swapped"),
                runner=runner,
            )
            if not cap.ok:
                return _reject(cap.reason or "missing_audit_record", cap.detail)
            audit_doc, audit_sha, a_reason, a_detail = _load_trusted_audit_record(ledger, clean_node)
        if a_reason is not None or audit_doc is None or audit_sha is None:
            return _reject(a_reason or "missing_audit_record", a_detail)

        rres = verify_review_evidence(
            vdoc,
            audit_record=audit_doc,
            repo_path=rev_repo_path,
            expected_repo=norm_repo,
            expected_base=norm_base,
            expected_tip=pinned_tip,
            require_writer_family=False,
            runner=runner,
            _use_pinned_tip=True,
        )
        if not rres.ok or rres.served_family is None or rres.served_model is None or rres.session is None:
            return _reject(
                rres.reason or "review_failed",
                rres.detail,
                family=rres.served_family,
                model=rres.served_model,
                rev_results=(rres,),
            )
        if rres.diff_sha256 != intake.diff_sha256:
            return _reject("diff_hash_mismatch", "recomputed review diff_sha256 mismatches intake diff_sha256", family=rres.served_family, model=rres.served_model)

        try:
            ev = _build_whitelisted_event(
                "accept",
                timestamp=ts,
                node=clean_node,
                graph=graph,
                repo=norm_repo,
                node_type="review",
                risk=risk,
                feature=feature,
                sample_ref=f"verdict:{vsha}",
                commit=norm_base,
                sha=pinned_tip,
                diff_sha256=intake.diff_sha256,
                status="accepted",
                attempt=attempt,
                fence=fence,
                family=rres.served_family,
                model=rres.served_model,
                routing=routing,
            )
        except LedgerError as exc:
            return _reject("invalid_ledger_metadata", str(exc), family=rres.served_family, model=rres.served_model)

        with ledger.exclusive_lock():
            re_err, re_detail = _reverify_tip_before_ledger_write()
            if re_err is not None:
                return _reject(re_err, re_detail, family=rres.served_family, model=rres.served_model)
            store_err = _store_accepted_review_record(
                ledger,
                node=clean_node,
                session=rres.session,
                repo=norm_repo,
                base_sha=norm_base,
                tip_sha=pinned_tip,
                diff_sha256=intake.diff_sha256,
                verdict_doc=vdoc,
                verdict_sha256=vsha,
                audit_sha256=audit_sha,
                served_family=rres.served_family,
                served_model=rres.served_model,
            )
            if store_err is not None:
                return _reject("store_write_failed", store_err, family=rres.served_family, model=rres.served_model)
            try:
                ledger.append(ev)
            except (LedgerError, OSError) as exc:
                return _reject("ledger_write_failed", str(exc), family=rres.served_family, model=rres.served_model)
        return AcceptResult(ok=True, event_type="accept", intake=intake, reviews=(rres,), ledger_event=ev)

    # Write node Gate 2a: Never accept inline verdicts!
    if verdict is not None or reviews is not None:
        return _reject(
            "inline_verdict_forbidden",
            "writer accept must read already-accepted review verdicts from Workro's store via review_nodes, never inline verdicts",
        )

    # Write node Gate 2b: Resolve trusted writer actual identity (strict schema + receipt family/model consistency).
    eff_writer_family, eff_writer_model, wf_reason, wf_detail = _resolve_trusted_writer_actual_family(
        ledger=ledger,
        node=clean_node,
        repo=norm_repo,
        graph=graph,
        attempt=attempt,
        fence=fence,
        writer_actual=writer_actual,
        writer_family=writer_family,
    )
    if wf_reason is not None or eff_writer_family is None:
        return _reject(wf_reason or "missing_writer_actual_identity", wf_detail)

    # Write node Gate 2c: Validate review_nodes list.
    if review_nodes is None or isinstance(review_nodes, (str, bytes)) or not isinstance(review_nodes, Sequence):
        reason = "insufficient_high_risk_reviews" if risk == "high" else "missing_review_evidence"
        return _reject(reason, "review_nodes sequence is required to load accepted reviews from Workro's store")

    clean_rev_nodes: List[str] = []
    for rn in review_nodes:
        if not _is_nonempty_str(rn) or _has_control_chars(rn):
            return _reject("missing_reviewer_intake_proof", f"invalid review node id: {rn!r}")
        clean_rev_nodes.append(rn.strip())

    required_reviews = 2 if risk == "high" else 1
    if len(clean_rev_nodes) < required_reviews:
        reason = "insufficient_high_risk_reviews" if risk == "high" else "missing_review_evidence"
        return _reject(reason, f"risk={risk} requires at least {required_reviews} accepted review node(s)")

    if expected_verdict_digests is not None:
        if not isinstance(expected_verdict_digests, Mapping):
            return _reject("verdict_digest_mismatch", "expected_verdict_digests must be a mapping")
        if not set(expected_verdict_digests.keys()).issubset(set(clean_rev_nodes)):
            return _reject("verdict_digest_mismatch", "expected_verdict_digests contains unknown review node key")

    # Write node Gate 2d: Pre-validate trusted repo_policy before snapshotting.
    parsed_cmds, pol_reason, pol_detail = _extract_trusted_verify_commands(
        repo_policy if repo_policy is not None else {}, expected_repo=norm_repo
    )
    if pol_reason is not None or parsed_cmds is None:
        return _reject(pol_reason or "missing_repo_policy", pol_detail)

    # Use ONE pinned detached snapshot checkout at pinned_tip strictly from the engine clean repo.
    if linked_snap_dir is not None and linked_clean_home is not None:
        snapshot_dir = linked_snap_dir
        clean_home = linked_clean_home
    else:
        tmp_root, snapshot_dir, clean_home, snap_err = _create_pinned_snapshot(
            clean_repo_dir, pinned_tip, base_sha=norm_base, runner=runner
        )
        if tmp_root is not None:
            snapshot_roots.append(tmp_root)
        if snap_err is not None or tmp_root is None or snapshot_dir is None or clean_home is None:
            vfail = snap_err or VerifyResult(ok=False, reason="checkout_failed", detail="failed to create pinned snapshot", red_class="infra_red")
            return _reject(
                vfail.reason or "checkout_failed",
                vfail.detail,
                status="infra_retry" if vfail.red_class == "infra_red" else "rejected",
                exit_code=vfail.exit_code,
                verify_res=vfail,
            )

    snap_diff_sha, _snap_diff_text, snap_diff_err = compute_diff_sha256(
        snapshot_dir, norm_base, pinned_tip, runner=runner
    )
    if snap_diff_err is not None or snap_diff_sha != intake.diff_sha256:
        return _reject("diff_hash_mismatch", "pinned snapshot diff_sha256 differs from intake diff_sha256")

    ledger_events, l_reason, l_detail = _safe_read_ledger_events(ledger)
    if l_reason is not None or ledger_events is None:
        return _reject(l_reason or "corrupt_ledger", l_detail)
    review_results: List[ReviewEvidenceResult] = []
    seen_reviewer_families: Set[str] = set()
    seen_review_nodes: Set[str] = set()

    for rev_node in clean_rev_nodes:
        # Load accepted review record from Workro's own store (never inline).
        acc_rev, acc_reason, acc_detail = _load_accepted_review_record(ledger, rev_node)
        if acc_reason is not None or acc_rev is None:
            return _reject(acc_reason or "missing_reviewer_intake_proof", acc_detail, rev_results=tuple(review_results))

        # Compare full verdict digest if caller specified expected digest.
        stored_vsha = acc_rev["verdict_sha256"]
        if expected_verdict_digests is not None and rev_node in expected_verdict_digests:
            exp_d = _normalize_sha256(expected_verdict_digests[rev_node])
            if exp_d is None or exp_d != stored_vsha:
                return _reject(
                    "verdict_digest_mismatch",
                    f"verdict digest for {rev_node!r} disagrees with stored accepted review digest",
                    rev_results=tuple(review_results),
                )

        # Load trusted audit record from Workro's store and confirm its digest matches accepted review.
        audit_doc, audit_sha, a_reason, a_detail = _load_trusted_audit_record(ledger, rev_node)
        if a_reason is not None or audit_doc is None or audit_sha is None:
            return _reject(a_reason or "missing_audit_record", a_detail, rev_results=tuple(review_results))
        if audit_sha != acc_rev["audit_sha256"]:
            return _reject("audit_digest_mismatch", f"audit record digest changed for {rev_node!r}", rev_results=tuple(review_results))

        # Verify stored verdict + stored audit against the pinned detached snapshot.
        rres = verify_review_evidence(
            acc_rev["verdict"],
            audit_record=audit_doc,
            repo_path=snapshot_dir,
            expected_repo=norm_repo,
            expected_base=norm_base,
            expected_tip=pinned_tip,
            writer_family=eff_writer_family,
            excluded_families=excluded_families,
            require_writer_family=True,
            runner=runner,
            _use_pinned_tip=True,
        )
        review_results.append(rres)
        if not rres.ok or rres.served_family is None or rres.served_model is None:
            return _reject(
                rres.reason or "review_failed",
                rres.detail,
                family=rres.served_family,
                model=rres.served_model,
                rev_results=tuple(review_results),
            )

        # Verify stored accepted review metadata agrees with re-verified evidence.
        if (
            acc_rev["repo"] != norm_repo
            or acc_rev["base"] != norm_base
            or acc_rev["tip"] != pinned_tip
            or acc_rev["diff_sha256"] != snap_diff_sha
            or acc_rev["session"] != rres.session
            or acc_rev["served_family"] != rres.served_family
            or acc_rev["served_model"] != rres.served_model
        ):
            return _reject(
                "missing_reviewer_intake_proof",
                f"stored accepted review metadata for {rev_node!r} disagrees with verified evidence",
                family=rres.served_family,
                model=rres.served_model,
                rev_results=tuple(review_results),
            )

        # Verify bound ledger review accept record (including full verdict digest in sample_ref!).
        if not _has_bound_reviewer_intake_proof(
            ledger_events,
            review_node=rev_node,
            repo=norm_repo,
            base_sha=norm_base,
            tip_sha=pinned_tip,
            diff_sha256=snap_diff_sha,
            verdict_sha256=stored_vsha,
            served_family=rres.served_family,
            served_model=rres.served_model,
        ):
            return _reject(
                "verdict_digest_mismatch",
                f"ledger review accept record missing or verdict digest mismatch for {rev_node!r}",
                family=rres.served_family,
                model=rres.served_model,
                rev_results=tuple(review_results),
            )

        seen_review_nodes.add(rev_node)
        seen_reviewer_families.add(rres.served_family)

    if risk == "high" and (len(seen_reviewer_families) < 2 or len(seen_review_nodes) < 2):
        return _reject(
            "duplicate_reviewer_family",
            "high-risk acceptance requires two distinct review nodes from distinct non-writer families",
            rev_results=tuple(review_results),
        )

    # Gate 3: Run trusted policy verify_commands inside the pinned detached snapshot.
    verify = _execute_verify_commands_in_checkout(
        snapshot_dir, clean_home, parsed_cmds, runner=runner, timeout_s=DEFAULT_VERIFY_TIMEOUT_S
    )
    if not verify.ok:
        reject_status = (
            "infra_retry"
            if verify.red_class == "infra_red"
            else ("rework" if verify.red_class == "test_red" else "rejected")
        )
        reject_reason = verify.red_class if verify.reason in VALID_RED_CLASSES else (verify.reason or "verify_failed")
        return _reject(
            reject_reason,
            verify.detail,
            status=reject_status,
            exit_code=verify.exit_code,
            rev_results=tuple(review_results),
            verify_res=verify,
        )

    try:
        accept_ev = _build_whitelisted_event(
            "accept",
            timestamp=ts,
            node=clean_node,
            graph=graph,
            repo=norm_repo,
            node_type=eff_node_type,
            risk=risk,
            feature=feature,
            commit=norm_base,
            sha=pinned_tip,
            diff_sha256=snap_diff_sha,
            status="accepted",
            exit_code=0,
            attempt=attempt,
            fence=fence,
            family=eff_writer_family,
            model=eff_writer_model,
            routing=routing,
        )
    except LedgerError as exc:
        return _reject(
            "invalid_ledger_metadata",
            str(exc),
            rev_results=tuple(review_results),
            verify_res=verify,
        )

    # Final atomic decision under ledger lock: re-verify tip before writing accept.
    with ledger.exclusive_lock():
        re_err, re_detail = _reverify_tip_before_ledger_write()
        if re_err is not None:
            return _reject(
                re_err,
                re_detail,
                rev_results=tuple(review_results),
                verify_res=verify,
            )
        try:
            ledger.append(accept_ev)
        except (LedgerError, OSError) as exc:
            return _reject(
                "ledger_write_failed",
                str(exc),
                rev_results=tuple(review_results),
                verify_res=verify,
            )

    return AcceptResult(
        ok=True,
        event_type="accept",
        intake=intake,
        reviews=tuple(review_results),
        verify=verify,
        ledger_event=accept_ev,
    )


# ---------------------------------------------------------------------------
# 5. PR opening verified against ledger accept + strict server readings
# ---------------------------------------------------------------------------


def _parse_ls_remote_heads_strict(stdout: str, branch: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    target_ref = f"refs/heads/{branch}"
    matched_shas: List[str] = []
    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) != 2:
            return None, "ls_remote_malformed", f"malformed ls-remote line: {raw_line!r}"
        sha_cand = _normalize_git_sha(parts[0])
        ref_name = parts[1]
        if sha_cand is None:
            return None, "ls_remote_malformed", f"invalid SHA in ls-remote line: {raw_line!r}"
        if ref_name != target_ref:
            return None, "ls_remote_ambiguous", f"unexpected ref in ls-remote output: {ref_name!r}"
        matched_shas.append(sha_cand)

    if len(matched_shas) == 0:
        return None, "remote_branch_missing", f"git ls-remote does not report {target_ref}"
    if len(matched_shas) > 1:
        return None, "ls_remote_ambiguous", f"git ls-remote returned {len(matched_shas)} entries for {target_ref}"
    return matched_shas[0], None, None


def _validate_pr_url(
    pr_url: Any,
    expected_repo: str,
    expected_number: int,
    *,
    expected_host: str = "github.com",
) -> Tuple[Optional[str], Optional[str]]:
    """Safely validate gh pr view URL; never raises ValueError on malformed URLs."""
    if not _is_clean_str(pr_url):
        return "pr_url_mismatch", "gh pr view missing or untrimmed PR url"
    try:
        parsed = urlparse(pr_url)
        port = parsed.port
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
    except ValueError as exc:
        return "pr_url_mismatch", f"malformed PR url: {exc}"
    if parsed.scheme != "https" or not hostname or port is not None or username or password:
        return "pr_url_mismatch", f"malformed or insecure PR url: {pr_url!r}"
    if hostname.lower() != expected_host.lower():
        return "pr_url_mismatch", f"PR url host {hostname!r} does not match {expected_host!r}"
    if parsed.query or parsed.fragment:
        return "pr_url_mismatch", f"PR url must not contain query or fragment: {pr_url!r}"
    m = _PR_URL_PATH_RE.match(parsed.path)
    if not m:
        return "pr_url_mismatch", f"PR url path does not match /<owner>/<repo>/pull/<num>: {pr_url!r}"
    url_repo, url_num = m.group(1), int(m.group(2))
    if url_repo.lower() != expected_repo.lower():
        return "pr_url_mismatch", f"PR url targets repo {url_repo!r}, not {expected_repo!r}"
    if url_num != expected_number:
        return "pr_url_mismatch", f"PR url number {url_num} disagrees with pr number {expected_number}"
    return None, None


def _validate_gh_pr_view_json(
    raw_stdout: str,
    *,
    expected_repo: str,
    expected_branch: str,
    expected_base: str,
    expected_tip: str,
) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str]]:
    """Strictly parse and validate gh pr view JSON (rejecting dup keys, cross-repo forks, malformed URLs)."""
    pr_doc, json_err = _loads_json_strict(raw_stdout)
    if json_err is not None or pr_doc is None:
        return None, None, "pr_view_malformed", json_err or "gh pr view returned invalid JSON"

    key_err = _check_exact_keys(pr_doc, GH_PR_VIEW_EXACT_KEYS, "gh pr view")
    if key_err is not None:
        return None, None, "pr_view_malformed", key_err

    pr_number = pr_doc["number"]
    pr_url = pr_doc["url"]
    pr_state = pr_doc["state"]
    pr_head_ref = pr_doc["headRefName"]
    raw_head_oid = pr_doc["headRefOid"]
    pr_base_ref = pr_doc["baseRefName"]
    is_cross_repo = pr_doc["isCrossRepository"]
    head_repo = pr_doc["headRepository"]
    head_owner = pr_doc["headRepositoryOwner"]

    if not _is_strict_int(pr_number) or pr_number < 1:
        return None, None, "pr_view_malformed", "gh pr view number must be strict positive int"
    if not _is_clean_str(pr_state) or pr_state.upper() != "OPEN":
        return None, None, "pr_not_open", f"gh pr view reported non-OPEN state: {pr_state!r}"
    if not _is_strict_bool(is_cross_repo):
        return None, None, "pr_view_malformed", "gh pr view isCrossRepository must be strict bool"
    if is_cross_repo is not False:
        return None, None, "pr_cross_repository_forbidden", "cross-repository fork PRs are forbidden"

    if pr_head_ref != expected_branch or pr_base_ref != expected_base:
        return None, None, "pr_branch_mismatch", f"gh pr view branch mismatch (head={pr_head_ref!r}, base={pr_base_ref!r})"
    pr_head_oid = _normalize_git_sha(raw_head_oid) if _is_clean_str(raw_head_oid) else None
    if pr_head_oid != expected_tip:
        return None, None, "pr_head_sha_mismatch", f"gh pr view headRefOid {raw_head_oid!r} != expected tip {expected_tip!r}"

    expected_owner, expected_name = expected_repo.split("/", 1)

    if not isinstance(head_repo, Mapping):
        return None, None, "pr_view_malformed", "gh pr view headRepository must be an object"
    if not set(head_repo.keys()).issubset(GH_HEAD_REPO_ALLOWED_KEYS) or "name" not in head_repo:
        return None, None, "pr_view_malformed", "gh pr view headRepository has unexpected or missing keys"
    hr_name = head_repo["name"]
    if not _is_clean_str(hr_name) or hr_name.lower() != expected_name.lower():
        return None, None, "pr_head_repository_mismatch", f"gh pr view headRepository.name {hr_name!r} != {expected_name!r}"
    if "nameWithOwner" in head_repo:
        hr_nwo = head_repo["nameWithOwner"]
        if not _is_clean_str(hr_nwo) or hr_nwo.lower() != expected_repo.lower():
            return None, None, "pr_head_repository_mismatch", f"gh pr view headRepository.nameWithOwner {hr_nwo!r} != {expected_repo!r}"
    if "id" in head_repo and not _is_clean_str(head_repo["id"]):
        return None, None, "pr_view_malformed", "gh pr view headRepository.id must be clean non-empty string"

    if not isinstance(head_owner, Mapping):
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner must be an object"
    if not set(head_owner.keys()).issubset(GH_HEAD_OWNER_ALLOWED_KEYS) or "login" not in head_owner:
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner has unexpected or missing keys"
    ho_login = head_owner["login"]
    if not _is_clean_str(ho_login) or ho_login.lower() != expected_owner.lower():
        return None, None, "pr_head_repository_mismatch", f"gh pr view headRepositoryOwner.login {ho_login!r} != {expected_owner!r}"
    if "id" in head_owner and not _is_clean_str(head_owner["id"]):
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner.id must be clean non-empty string"
    if "name" in head_owner and head_owner["name"] is not None and not isinstance(head_owner["name"], str):
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner.name must be string or null"

    url_reason, url_detail = _validate_pr_url(pr_url, expected_repo, pr_number)
    if url_reason is not None:
        return None, None, url_reason, url_detail

    return pr_number, pr_url, None, None


def verify_head_matches(
    repo_path: Union[str, Path],
    expected_tip: str,
    *,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Verify live worktree HEAD still points to expected_tip without executing git inside repo_path."""
    del runner
    norm_tip = _normalize_git_sha(expected_tip)
    if norm_tip is None:
        return False, None, "invalid_tip", "expected_tip must be a valid commit SHA"
    wt_git, err, detail = resolve_worktree_git_source(
        Path(repo_path),
        main_repo_path=main_repo_path,
        expected_worktree_path=expected_worktree_path,
    )
    if err is not None or wt_git is None or wt_git.head_sha is None:
        return False, None, "head_unreadable", detail or err or "cannot resolve live worktree HEAD"
    live_head = wt_git.head_sha
    if live_head != norm_tip:
        return (
            False,
            live_head,
            "head_changed_after_accept",
            f"worktree HEAD {live_head} changed after accept of {norm_tip}",
        )
    return True, live_head, None, None


def open_pr(
    repo_path: Union[str, Path],
    repo: str,
    branch: str,
    base_branch: str,
    tip_sha: str,
    title: str,
    body: str,
    *,
    push_url: Optional[str] = None,
    push_credential: Optional[Union[PushCredential, Mapping[str, Any]]] = None,
    remote: Optional[str] = None,
    ledger: Optional[Ledger] = None,
    node: Optional[str] = None,
    graph: Optional[str] = None,
    risk: Optional[str] = None,
    diff_sha256: Optional[str] = None,
    routing: Optional[Mapping[str, Any]] = None,
    verify_head: bool = False,
    pre_push_check: Optional[Callable[[], Optional[str]]] = None,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
) -> OpenPRResult:
    """Push from engine clean repo to explicit trusted push_url and open PR via gh in an empty cwd."""
    del remote  # Never read remote.* from any repo's git config; explicit push_url is required.
    if not isinstance(ledger, Ledger):
        return OpenPRResult(ok=False, reason="missing_accept_record", detail="open_pr requires a Ledger with a bound accept record")

    ts, now_err = _resolve_now_safe(now)
    if now_err is not None or ts is None:
        ev = _record_reject(ledger, reason="invalid_timestamp", timestamp=time.time())
        return OpenPRResult(ok=False, reason="invalid_timestamp", detail=now_err, ledger_event=ev)

    def _reject_early(reason: str, detail: str, **kw: Any) -> OpenPRResult:
        ev = _record_reject(ledger, reason=reason, timestamp=ts, **kw)
        return OpenPRResult(ok=False, reason=reason, detail=_redact_error_text(detail), ledger_event=ev)

    if not isinstance(repo_path, (str, Path)) or not str(repo_path).strip():
        return _reject_early("invalid_worker_path", "repo_path must be a non-empty path")
    if not _is_valid_repo_name(repo):
        return _reject_early("invalid_repo", "repo must be canonical owner/name")
    norm_repo = repo.strip()
    if risk is not None and (not isinstance(risk, str) or risk not in VALID_RISK_LEVELS):
        return _reject_early("invalid_risk", f"invalid risk tier: {risk!r}", repo=norm_repo)
    if not _is_nonempty_str(node) or _has_control_chars(node):
        return _reject_early("missing_accept_record", "open_pr requires a non-empty node id bound to an accept record", repo=norm_repo)
    clean_node = node.strip()
    if not _is_valid_branch_name(branch):
        return _reject_early("invalid_branch", f"invalid branch name: {branch!r}", node=clean_node, repo=norm_repo)
    if branch in PROTECTED_DEFAULT_BRANCHES:
        return _reject_early("protected_branch_forbidden", f"refusing to push default branch {branch!r}", node=clean_node, repo=norm_repo)
    if not _is_valid_branch_name(base_branch):
        return _reject_early("invalid_base_branch", f"invalid base_branch: {base_branch!r}", node=clean_node, repo=norm_repo)
    if branch == base_branch:
        return _reject_early("branch_equals_base", "head branch must differ from base branch", node=clean_node, repo=norm_repo)
    if push_url is None:
        return _reject_early("missing_push_url", "explicit operator-configured push_url is required", node=clean_node, repo=norm_repo)
    if not _is_valid_push_url(push_url):
        return _reject_early("invalid_push_url", "invalid git push_url", node=clean_node, repo=norm_repo)
    clean_push_url = push_url
    cred: Optional[PushCredential] = None
    if push_credential is not None:
        cred, cred_reason = parse_push_credential(push_credential, forbidden_roots=(repo_path,), push_url=clean_push_url)
        if cred_reason is not None or cred is None:
            return _reject_early(cred_reason or "invalid_push_credential", cred_reason or "invalid push_credential", node=clean_node, repo=norm_repo)
    norm_tip = _normalize_git_sha(tip_sha)
    if norm_tip is None:
        return _reject_early("invalid_tip", "tip_sha must be a valid commit SHA", node=clean_node, repo=norm_repo)
    norm_diff = _normalize_sha256(diff_sha256) if diff_sha256 is not None else None
    if diff_sha256 is not None and norm_diff is None:
        return _reject_early("invalid_diff_sha256", "diff_sha256 must be a valid 64-hex SHA-256", node=clean_node, repo=norm_repo, sha=norm_tip)
    if not _is_nonempty_str(title) or not _is_nonempty_str(body):
        return _reject_early("invalid_pr_metadata", "PR title and body must be non-empty", node=clean_node, repo=norm_repo, sha=norm_tip)

    def _fail_pr(
        reason: str,
        detail: str,
        *,
        exit_code: Optional[int] = None,
        void_accept: bool = True,
    ) -> OpenPRResult:
        common = dict(
            node=clean_node, graph=graph, repo=norm_repo, risk=risk, sha=norm_tip,
            diff_sha256=norm_diff, exit_code=exit_code, routing=routing,
        )
        if void_accept:
            led_ev = _record_reject(ledger, reason=reason, timestamp=ts, **common)
        else:
            led_ev = _record_pr_open_failed(ledger, reason=reason, timestamp=ts, **common)
        return OpenPRResult(ok=False, reason=reason, detail=_redact_error_text(detail), branch=branch, base_branch=base_branch, tip_sha=norm_tip, ledger_event=led_ev)

    lock_ctx = ledger.exclusive_lock() if pre_push_check is not None else contextlib.nullcontext()
    with lock_ctx:
        if pre_push_check is not None:
            check_err = pre_push_check()
            if check_err is not None:
                return OpenPRResult(ok=False, reason=check_err, detail="pre-push lock check refused", branch=branch, base_branch=base_branch, tip_sha=norm_tip)

        ledger_events, l_reason, l_detail = _safe_read_ledger_events(ledger)
        if l_reason is not None or ledger_events is None:
            return _fail_pr(l_reason or "corrupt_ledger", l_detail or "corrupt ledger")
        if not _has_bound_accept_record(ledger_events, repo=norm_repo, node=clean_node, tip_sha=norm_tip, diff_sha256=norm_diff):
            return _fail_pr("missing_accept_record", f"no verifiable accept record in ledger bound to repo={norm_repo!r}, node={clean_node!r}, tip={norm_tip}")

        if verify_head:
            head_ok, _live_head, head_reason, head_detail = verify_head_matches(repo_path, norm_tip, runner=runner)
            if not head_ok:
                reason, detail = head_reason or "head_changed_after_accept", head_detail or "worktree HEAD changed after accept"
                if pre_push_check is not None:
                    return OpenPRResult(ok=False, reason=reason, detail=detail, branch=branch, base_branch=base_branch, tip_sha=norm_tip)
                return _fail_pr(reason, detail)

        push_repo, clean_roots, push_home = Path(repo_path), [], None
        clean_repos_root = os.path.realpath(str(Path(ledger.state_dir) / "clean-repos"))
        cred_args = ["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"] if cred else []
        try:
            if (os.path.lexists(push_repo / ".git") or os.path.isfile(push_repo / "HEAD")) and not _is_path_within_dir(push_repo, clean_repos_root):
                c_dir, c_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
                    push_repo, state_dir=ledger.state_dir, runner=runner, snapshot_roots=clean_roots,
                    include_source_head=_source_head_is_resolvable(push_repo),
                )
                if f_err is not None or c_dir is None:
                    return _fail_pr("git_push_failed", f_detail or "failed to fetch repo into engine clean repo")
                push_repo, push_home = c_dir, c_home
            if push_home is None:
                push_home = os.path.realpath(tempfile.mkdtemp(prefix="workro-push-home-"))
                clean_roots.append(push_home)
            git_env, env_err = _push_git_env(push_home, cred)
            if env_err is not None or git_env is None:
                return _fail_pr("invalid_push_credential", env_err or "invalid push_credential environment")

            push_res, push_err = _invoke_runner(
                runner,
                ["git", "-C", str(push_repo), "-c", "protocol.ext.allow=never", *cred_args, "push", "--no-verify", "--", clean_push_url, f"{norm_tip}:refs/heads/{branch}"],
                env=git_env,
            )
            if push_err is not None or push_res is None or push_res.returncode != 0:
                return _fail_pr("git_push_failed", push_err or (push_res.stderr.strip() if push_res else "git push failed"), exit_code=push_res.returncode if push_res else -1)

            gh_cwd = os.path.realpath(tempfile.mkdtemp(prefix="workro-gh-"))
            try:
                create_res, create_err = _invoke_runner(
                    runner,
                    ["gh", "pr", "create", "--repo", norm_repo, "--base", base_branch, "--head", branch, "--title", title, "--body", body],
                    cwd=gh_cwd,
                )
                if create_err is not None or create_res is None or create_res.returncode != 0:
                    return _fail_pr(
                        "gh_pr_create_failed",
                        create_err or (create_res.stderr.strip() if create_res else "gh pr create failed"),
                        exit_code=create_res.returncode if create_res else -1,
                        void_accept=False,
                    )

                ls_res, ls_err = _invoke_runner(
                    runner,
                    ["git", "-C", str(push_repo), "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--heads", "--", clean_push_url, f"refs/heads/{branch}"],
                    env=git_env,
                )
                if ls_err is not None or ls_res is None or ls_res.returncode != 0:
                    return _fail_pr("ls_remote_failed", ls_err or (ls_res.stderr.strip() if ls_res else "git ls-remote failed"), exit_code=ls_res.returncode if ls_res else -1)
                remote_sha, ls_reason, ls_detail = _parse_ls_remote_heads_strict(ls_res.stdout, branch)
                if ls_reason is not None or remote_sha is None:
                    return _fail_pr(ls_reason or "remote_branch_missing", ls_detail or "ls-remote verification failed")
                if remote_sha != norm_tip:
                    return _fail_pr("remote_branch_sha_mismatch", f"remote branch SHA {remote_sha} != expected tip {norm_tip}")

                view_res, view_err = _invoke_runner(
                    runner,
                    ["gh", "pr", "view", branch, "--repo", norm_repo, "--json", "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner"],
                    cwd=gh_cwd,
                )
            finally:
                shutil.rmtree(gh_cwd, ignore_errors=True)
        finally:
            for root in clean_roots:
                shutil.rmtree(root, ignore_errors=True)
        if view_err is not None or view_res is None or view_res.returncode != 0:
            return _fail_pr(
                "pr_view_failed",
                view_err or (view_res.stderr.strip() if view_res else "gh pr view failed"),
                exit_code=view_res.returncode if view_res else -1,
                void_accept=False,
            )

        pr_number, pr_url, view_reason, view_detail = _validate_gh_pr_view_json(
            view_res.stdout, expected_repo=norm_repo, expected_branch=branch, expected_base=base_branch, expected_tip=norm_tip
        )
        if view_reason is not None or pr_number is None or pr_url is None:
            return _fail_pr(
                view_reason or "pr_view_malformed",
                view_detail or "gh pr view validation failed",
                void_accept=False,
            )

        try:
            ledger_ev = _build_whitelisted_event(
                "pr_opened", timestamp=ts, node=clean_node, graph=graph, repo=norm_repo, risk=risk,
                sha=norm_tip, diff_sha256=norm_diff, pr_number=pr_number, status="opened", routing=routing,
            )
            ledger.append(ledger_ev)
        except (LedgerError, OSError) as exc:
            return _fail_pr("invalid_ledger_metadata", str(exc), void_accept=False)

        return OpenPRResult(ok=True, branch=branch, base_branch=base_branch, tip_sha=norm_tip, pr_number=pr_number, pr_url=pr_url, ledger_event=ledger_ev)


def open_remote_pr(
    *,
    ledger: Ledger,
    node: str,
    repo: str,
    branch: str,
    base_branch: str,
    base_sha: str,
    tip_sha: str,
    title: str,
    body_file: Union[str, Path],
    push_url: str,
    push_credential: Optional[Union[PushCredential, Mapping[str, Any]]] = None,
    git_cmd: str = "git",
    forbidden_roots: Sequence[Union[str, Path]] = (),
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
) -> OpenPRResult:
    """Open the PR for a remote writer's already-pushed branch, bound to its remote guard accept.

    Mirrors open_pr's checks without pushing: the remote ref must equal the accepted tip before and after
    ``gh pr create`` and the PR head oid must equal it too. Runs under ``ledger.exclusive_lock()`` so the
    accept/pr_opened check and the pr_opened append cannot interleave with another driver.
    """
    with ledger.exclusive_lock():
        return _open_remote_pr_locked(ledger=ledger, node=node, repo=repo, branch=branch, base_branch=base_branch, base_sha=base_sha,
                                      tip_sha=tip_sha, title=title, body_file=body_file, push_url=push_url, push_credential=push_credential,
                                      git_cmd=git_cmd, forbidden_roots=forbidden_roots, runner=runner, now=now)


def _open_remote_pr_locked(
    *, ledger: Ledger, node: str, repo: str, branch: str, base_branch: str, base_sha: str, tip_sha: str, title: str,
    body_file: Union[str, Path], push_url: str, push_credential: Optional[Union[PushCredential, Mapping[str, Any]]],
    git_cmd: str, forbidden_roots: Sequence[Union[str, Path]], runner: Optional[RunnerFn], now: Optional[float],
) -> OpenPRResult:
    ts = time.time() if now is None else now
    norm_base, norm_tip = _normalize_git_sha(base_sha), _normalize_git_sha(tip_sha)
    if not (_is_valid_repo_name(repo) and _is_valid_branch_name(branch) and _is_valid_branch_name(base_branch)) or branch in PROTECTED_DEFAULT_BRANCHES or branch == base_branch:
        return OpenPRResult(ok=False, reason="invalid_branch", detail="invalid repo, branch or base branch")
    if norm_base is None or norm_tip is None:
        return OpenPRResult(ok=False, reason="invalid_tip", detail="base and tip must be commit SHAs")
    if push_url is None or not _is_valid_push_url(push_url):
        return OpenPRResult(ok=False, reason="invalid_push_url", detail="invalid git push_url")
    events, l_reason, l_detail = _safe_read_ledger_events(ledger)
    if l_reason is not None or events is None:
        return OpenPRResult(ok=False, reason=l_reason or "corrupt_ledger", detail=l_detail or "corrupt ledger")
    acc = find_remote_accept(events, node=node, repo=repo, base_sha=norm_base, tip_sha=norm_tip)
    if acc is None:
        return OpenPRResult(ok=False, reason="missing_accept_record", detail="no remote guard accept bound to this node, repo and tip")
    acc_idx = max(i for i, e in enumerate(events) if e is acc)
    diff = acc.get("diff_sha256")
    prior_pr = find_remote_pr_opened(events, after=acc_idx, node=node, repo=repo, tip_sha=norm_tip)
    if prior_pr is not None:
        return _prior_pr_outcome(prior_pr, repo)
    common = dict(node=node, node_type="implement", repo=repo, commit=norm_base, sha=norm_tip, diff_sha256=diff, attempt=acc.get("attempt"), fence=acc.get("fence"))

    def _fail(reason: str, detail: str, *, void_accept: bool, exit_code: Optional[int] = None) -> OpenPRResult:
        rec = _record_reject if void_accept else _record_pr_open_failed
        led_ev = rec(ledger, reason=reason, timestamp=ts, exit_code=exit_code, **common)
        return OpenPRResult(ok=False, reason=reason, detail=_redact_error_text(detail), branch=branch, base_branch=base_branch, tip_sha=norm_tip, ledger_event=led_ev)

    tmp = os.path.realpath(tempfile.mkdtemp(prefix="workro-remote-pr-"))
    try:
        cred: Optional[PushCredential] = None
        if push_credential is not None:
            cred, cred_reason = parse_push_credential(push_credential, forbidden_roots=(*forbidden_roots, tmp), push_url=push_url)
            if cred_reason is not None or cred is None:
                return OpenPRResult(ok=False, reason=cred_reason or "invalid_push_credential", detail="invalid push_credential")
        cred_args = ["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"] if cred else []
        home, gh_cwd = os.path.join(tmp, "home"), os.path.join(tmp, "gh")
        os.mkdir(home, 0o700)
        os.mkdir(gh_cwd, 0o700)
        git_env, env_err = _push_git_env(home, cred)
        if env_err is not None or git_env is None:
            return OpenPRResult(ok=False, reason="invalid_push_credential", detail=env_err or "invalid push_credential environment")
        git_env["GIT_CEILING_DIRECTORIES"] = tmp

        def _remote_sha() -> Tuple[Optional[str], Optional[str], str]:
            res, err = _invoke_runner(runner, [git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--heads", "--", push_url, f"refs/heads/{branch}"], cwd=home, env=git_env)
            if err is not None or res is None or res.returncode != 0:
                return None, "ls_remote_failed", err or (res.stderr.strip() if res else "git ls-remote failed")
            sha, reason, detail = _parse_ls_remote_heads_strict(res.stdout, branch)
            return sha, reason, detail or ""

        for phase in ("before", "after"):
            if phase == "after":
                create_res, create_err = _invoke_runner(runner, ["gh", "pr", "create", "--repo", repo, "--base", base_branch, "--head", branch, "--title", title, "--body-file", str(body_file)], cwd=gh_cwd)
                if create_err is not None or create_res is None or create_res.returncode != 0:
                    return _fail("gh_pr_create_failed", create_err or (create_res.stderr.strip() if create_res else "gh pr create failed"), void_accept=False, exit_code=create_res.returncode if create_res else -1)
            remote_sha, ls_reason, ls_detail = _remote_sha()
            if ls_reason is not None or remote_sha is None:
                return _fail(ls_reason or "remote_branch_missing", ls_detail or "ls-remote verification failed", void_accept=False)
            if remote_sha != norm_tip:
                return _fail("remote_branch_sha_mismatch", f"remote branch SHA {remote_sha} != accepted tip {norm_tip} ({phase} gh pr create)", void_accept=True)
        view_res, view_err = _invoke_runner(runner, ["gh", "pr", "view", branch, "--repo", repo, "--json", "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner"], cwd=gh_cwd)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if view_err is not None or view_res is None or view_res.returncode != 0:
        return _fail("pr_view_failed", view_err or (view_res.stderr.strip() if view_res else "gh pr view failed"), void_accept=False, exit_code=view_res.returncode if view_res else -1)
    pr_number, pr_url, view_reason, view_detail = _validate_gh_pr_view_json(view_res.stdout, expected_repo=repo, expected_branch=branch, expected_base=base_branch, expected_tip=norm_tip)
    if view_reason is not None or pr_number is None or pr_url is None:
        return _fail(view_reason or "pr_view_malformed", view_detail or "gh pr view validation failed", void_accept=view_reason == "pr_head_sha_mismatch")
    try:
        ev = _build_whitelisted_event("pr_opened", timestamp=ts, node=node, node_type="implement", repo=repo, commit=norm_base, sha=norm_tip, diff_sha256=diff, pr_number=pr_number, status="opened")
        ledger.append(ev)
    except (LedgerError, OSError) as exc:
        return OpenPRResult(ok=False, reason="ledger_write_failed", detail=exc.__class__.__name__, branch=branch, base_branch=base_branch, tip_sha=norm_tip)
    return OpenPRResult(ok=True, branch=branch, base_branch=base_branch, tip_sha=norm_tip, pr_number=pr_number, pr_url=pr_url, ledger_event=ev)
