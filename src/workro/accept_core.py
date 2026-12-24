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
GIT_SYMLINK_MODE, GIT_GITLINK_MODE = "120000", "160000"
# Default branches that open_pr must never push directly.
PROTECTED_DEFAULT_BRANCHES = frozenset({"main", "master"})
# Verdict decision strings accepted as a passing review outcome.
PASSING_VERDICTS = frozenset({"approve", "approved", "pass", "passed", "go", "ok"})
# Valid ledger enums (kept in sync with workro.ledger without importing private symbols).
VALID_NODE_TYPES = frozenset({"implement", "review", "diagnose", "host_accept", "merge", "replay"})
VALID_RISK_LEVELS = frozenset({"small", "normal", "high"})
# Single-family agent harnesses used to cross-check receipt consistency (multi-family harnesses like agy omitted).
_SINGLE_FAMILY_AGENTS = {"claude": "anthropic", "codex": "openai", "gemini": "google", "grok": "xai"}
# Allowlisted read-only command executables accepted for audit read evidence (never echo/printf/shells/awk).
ALLOWED_READ_EXECUTABLES = frozenset({"cat", "nl", "head", "tail", "grep", "rg", "diff", "cut"})
ALLOWED_GIT_READ_SUBCOMMANDS = frozenset({"diff", "show", "grep", "cat-file", "log"})
_FORBIDDEN_GIT_READ_FLAGS = frozenset({"--format", "--pretty", "--no-index", "--ext-diff", "--output"})
_SAFE_SED_RANGE_RE = re.compile(r"^\d+(?:,\d+)?p$")
# Exact key schemas per record (zero aliases, zero unknown keys).
VERDICT_EXACT_KEYS = frozenset({"repo", "base", "tip", "diff_sha256", "verdict"})
AUDIT_COMMAND_EXACT_KEYS = frozenset({"command", "exit_code", "stdout"})
MODEL_IDENTITY_EXACT_KEYS = frozenset({"requested", "served", "swapped"})
AUDIT_RECORD_EXACT_KEYS = frozenset({"session", "node", "repo", "base", "tip", "diff_sha256", "commands", "model_identity"})
ACCEPTED_REVIEW_EXACT_KEYS = frozenset({"node", "session", "repo", "base", "tip", "diff_sha256", "verdict_sha256", "verdict", "audit_sha256", "served_family", "served_model"})
WRITER_ACTUAL_EXACT_KEYS = frozenset({"family", "served_model"})
GH_PR_VIEW_EXACT_KEYS = frozenset({"number", "url", "state", "headRefName", "headRefOid", "baseRefName", "isCrossRepository", "headRepository", "headRepositoryOwner"})
GH_HEAD_REPO_ALLOWED_KEYS = frozenset({"id", "name", "nameWithOwner"})
GH_HEAD_OWNER_ALLOWED_KEYS = frozenset({"id", "login", "name"})
# Allowlisted base environment variables passed to untrusted verify_commands subprocesses.
_SAFE_VERIFY_ENV_KEYS = frozenset({"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "PYTHONIOENCODING", "VIRTUAL_ENV"})
# Git environment variables stripped so ambient env cannot hijack git directory resolution.
_STRIPPED_GIT_ENV_KEYS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_EXTERNAL_DIFF", "GIT_CURL_VERBOSE", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"})

_STRIPPED_GIT_ENV_PREFIXES = ("GIT_TRACE", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

_GIT_ISOLATION_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

_FORBIDDEN_PASSTHROUGH_ENV = frozenset({"HOME", "USERPROFILE", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE", "BASH_ENV", "ENV", "IFS", "PYTHONSTARTUP", "PYTHONPATH"})

_CRED_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*(?::[1-9][0-9]{0,4})?$")

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_CRED_ERROR_PATTERNS_LEGACY = (
    (re.compile(r"(://)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"(?i)(\bauthorization\s*:\s*(?:bearer|basic|token)\s+|\bbearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(\b(?:password|passwd|token|secret)\s*[=:]\s*['\"]?)[^\s\"']+"), r"\1[REDACTED]"),
)

# One shell argv token (allows mixed quoting; unclosed quotes consume through end of token).
_CRED_SECRET_VALUE_RE = (
    r"(?:(?:'(?:[^']|'')*(?:'|$))"
    r'|(?:"(?:[^"\\]|\\.)*(?:"|$))'
    r"|(?:[^\s\"']+))+"
)

_CRED_ERROR_PATTERNS_DISPLAY_EXTRA = (
    (re.compile(rf"(?i)(--password\s+){_CRED_SECRET_VALUE_RE}"), r"\1[REDACTED]"),
)

_CRED_ERROR_PATTERNS = (*_CRED_ERROR_PATTERNS_LEGACY, *_CRED_ERROR_PATTERNS_DISPLAY_EXTRA)

_CURL_CMD_SEGMENT_RE = re.compile(r"(?is)\bcurl\b.*?(?=(?:\s+(?:&&|\|\|))|(?:[;\n|&])|$)")
_CURL_U_BASIC_AUTH_RE = re.compile(rf"(?i)(-u\s+)([^\s:]+):({_CRED_SECRET_VALUE_RE})")

_CRED_ENV_ASSIGN_RE = re.compile(rf"\b([A-Za-z_][A-Za-z0-9_]*)=({_CRED_SECRET_VALUE_RE})")
_CRED_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?i)(?:^|_)(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|AUTH|CREDENTIAL|COOKIE)(?:_|$)"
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
MAX_VERIFY_TIMEOUT_S = 1800.0
_RUNNER_TIMEOUT_ERR = "runner unavailable: command timed out"

_GIT_TRIES, _GIT_PAUSE_S = 3, 2.0
_git_sleep, _git_clock = time.sleep, time.monotonic
_GIT_CALL_KINDS = frozenset({
    "init", "update_ref", "fetch", "clone", "checkout", "rev_parse", "for_each_ref", "merge_base", "diff", "ls_tree", "count_objects",
})
GIT_NO_ANSWER_REASONS = frozenset(f"git_no_answer_{kind}" for kind in _GIT_CALL_KINDS | {"call"})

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

def _result_dict(obj: Any) -> Dict[str, Any]:
    """Field dict for a result dataclass; tuples become lists for JSON-shaped callers."""
    return {
        name: list(value) if isinstance(value, tuple) else value
        for name, value in ((name, getattr(obj, name)) for name in obj.__dataclass_fields__)
    }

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
        return _result_dict(self)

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
        return _result_dict(self)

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
    timed_out: bool = False
    timeout_s: Optional[float] = None
    elapsed_s: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return _result_dict(self)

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
        doc = json.loads(raw, object_pairs_hook=_no_dup_object_pairs_hook, parse_constant=_reject_json_constant)
    except _DuplicateJSONKeyError as exc:
        return None, str(exc)
    except (ValueError, TypeError, RecursionError) as exc:
        return None, f"invalid JSON: {exc}"
    return (doc, None) if isinstance(doc, dict) else (None, "JSON root must be an object")

def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")

def _canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()

def _check_exact_keys(obj: Any, expected_keys: frozenset, label: str) -> Optional[str]:
    if not isinstance(obj, Mapping):
        return f"{label} must be a mapping"
    actual = set(obj.keys())
    if not all(isinstance(k, str) for k in actual):
        return f"{label} contains non-string keys"
    missing, extra = sorted(expected_keys - actual), sorted(actual - expected_keys)
    return f"{label} key mismatch (missing={missing}, extra={extra})" if missing or extra else None

def default_runner(argv: Sequence[str], *, cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None, timeout: Optional[float] = None) -> CommandResult:
    """Execute a subprocess command without a shell."""
    proc = subprocess.run(
        list(argv), cwd=cwd, env=dict(env) if env is not None else None, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
    )
    return CommandResult(returncode=int(proc.returncode), stdout=proc.stdout.decode("utf-8", "replace"), stderr=proc.stderr.decode("utf-8", "replace"))

def _decode_runner_text(value: Any) -> Any:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else value

def _runner_parts(raw: Any) -> Tuple[Any, Any, Any, Optional[str]]:
    """Normalize CommandResult or a 2/3-tuple into (rc, stdout, stderr, error)."""
    if isinstance(raw, CommandResult):
        return raw.returncode, raw.stdout, raw.stderr, None
    if isinstance(raw, tuple) and len(raw) == 3:
        return raw[0], raw[1], raw[2], None
    if isinstance(raw, tuple) and len(raw) == 2:
        return raw[0], raw[1], "", None
    return None, None, None, "runner returned malformed result"

def _invoke_runner(
    runner: Optional[RunnerFn], argv: Sequence[str], *, cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None, timeout: Optional[float] = DEFAULT_CMD_TIMEOUT_S,
) -> Tuple[Optional[CommandResult], Optional[str]]:
    """Invoke the injectable runner and normalize its output; fail closed on errors."""
    fn = default_runner if runner is None else runner
    try:
        raw = fn([str(x) for x in argv], cwd=cwd, env=env, timeout=timeout)
    except _GitNoAnswer:
        raise
    except subprocess.TimeoutExpired:
        return None, _RUNNER_TIMEOUT_ERR
    except OSError as exc:
        return None, f"runner unavailable: os error ({exc.__class__.__name__})"
    except Exception as exc:
        return None, f"runner unavailable: unexpected error ({exc.__class__.__name__})"
    rc, out, err, malformed = _runner_parts(raw)
    if malformed is not None:
        return None, malformed
    if not _is_strict_int(rc):
        return None, "runner returned non-integer returncode"
    out, err = _decode_runner_text(out), _decode_runner_text(err)
    if not isinstance(out, str) or not isinstance(err, str):
        return None, "runner returned non-string output"
    return CommandResult(returncode=rc, stdout=out, stderr=err), None

class _GitNoAnswer(Exception):
    """A git call of the acceptance gave no answer, which says nothing about the commit."""

    def __init__(self, kind: str, detail: str):
        self.reason, self.detail = f"git_no_answer_{kind}", _redact_error_text(detail)
        super().__init__(self.reason)

def _split_git_argv(argv: Sequence[str]) -> Tuple[List[str], str, List[str]]:
    """Split into (git with its global options, subcommand, arguments)."""
    idx = 1
    while argv[idx] in ("-C", "-c"):
        idx += 2
    return list(argv[:idx]), argv[idx], list(argv[idx + 1:])

def _drop_partial_checkout(argv: Sequence[str]) -> None:
    """Clear what a stopped clone or checkout left in the acceptance's own scratch, else the next try refuses it."""
    prefix, verb, args = _split_git_argv(argv)
    if verb == "clone":
        shutil.rmtree(args[-1], ignore_errors=True)
    elif verb == "checkout":
        root = Path(prefix[prefix.index("-C") + 1])
        entries = [p for p in root.iterdir() if p.name != ".git"] if root.is_dir() else []
        for path in (*entries, root / ".git" / "index", root / ".git" / "index.lock"):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    path.unlink()

def _drop_failed_fetch_locks(argv: Sequence[str]) -> None:
    """Remove ref locks left by a failed fetch in the acceptance's own scratch repository."""
    prefix, verb, _args = _split_git_argv(argv)
    if verb != "fetch" or "-C" not in prefix:
        return
    repo = Path(prefix[prefix.index("-C") + 1])
    dot_git = repo / ".git"
    if dot_git.is_dir() and not dot_git.is_symlink():
        git_dir = dot_git
    elif dot_git.exists() or dot_git.is_symlink():
        return
    else:
        git_dir = repo
    refs = git_dir / "refs"
    if refs.is_dir() and not refs.is_symlink():
        for root, dirs, files in os.walk(refs, topdown=True, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(root) / name).is_symlink()]
            for name in files:
                if not name.endswith(".lock"):
                    continue
                lock = Path(root) / name
                try:
                    if stat.S_ISREG(lock.lstat().st_mode):
                        lock.unlink()
                except OSError:
                    pass
    for name in ("FETCH_HEAD.lock", "packed-refs.lock", "shallow.lock"):
        lock = git_dir / name
        try:
            if stat.S_ISREG(lock.lstat().st_mode):
                lock.unlink()
        except OSError:
            pass

class _AcceptGit:
    """Runner for the git calls of one acceptance: returns only answers, repeats the rest, then raises _GitNoAnswer.

    All tries and pauses of a call share ``budget_s``, by default the time limit of that single call.
    ``answered`` names a failure that is an answer too.
    """

    def __init__(
        self, runner: Optional[RunnerFn], *, tries: int = _GIT_TRIES, budget_s: Optional[float] = None,
        answered: Optional[Callable[[CommandResult], bool]] = None,
    ):
        self.runner, self.tries, self.budget_s, self.answered = runner, tries, budget_s, answered

    def repeat(self, call: Callable[["_AcceptGit"], Any], limit_s: float) -> Any:
        end = _git_clock() + limit_s
        for left in reversed(range(self.tries)):
            try:
                return call(_AcceptGit(self.runner, tries=1, budget_s=end - _git_clock(), answered=self.answered))
            except _GitNoAnswer:
                if not left or end - _git_clock() <= _GIT_PAUSE_S:
                    raise
            _git_sleep(_GIT_PAUSE_S)

    def __call__(
        self, argv: Sequence[str], *, cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, str, str]:
        limit = DEFAULT_CMD_TIMEOUT_S if timeout is None else timeout
        if self.tries > 1:
            return self.repeat(
                lambda once: once(argv, cwd=cwd, env=env, timeout=limit), limit if self.budget_s is None else self.budget_s,
            )
        if self.budget_s is not None:
            limit = min(limit, self.budget_s)
        prefix, verb, args = _split_git_argv(argv)
        kind = verb.replace("-", "_")
        kind = kind if kind in _GIT_CALL_KINDS else "call"
        if limit <= 0:
            raise _GitNoAnswer(kind, "time limit reached")
        _drop_partial_checkout(argv)
        end = _git_clock() + limit
        res, err = _invoke_runner(self.runner, argv, cwd=cwd, env=env, timeout=limit)
        if res is None:
            if verb == "fetch":
                _drop_failed_fetch_locks(argv)
            raise _GitNoAnswer(kind, err or "git gave no result")
        answer = res.returncode == 0 or (verb == "merge-base" and res.returncode == 1)
        if not answer and res.returncode > 0 and verb in ("rev-parse", "merge-base"):
            # Both end with the same code for a missing commit and for a broken read; cat-file -e has a code for "missing".
            for sha in filter(None, (_normalize_git_sha(arg.removesuffix("^{commit}")) for arg in args)):
                probe, _ = _invoke_runner(self.runner, [*prefix, "cat-file", "-e", sha], cwd=cwd, env=env,
                                          timeout=max(0.001, end - _git_clock()))
                answer = answer or (probe is not None and probe.returncode == 1)
        if not answer and not (self.answered is not None and self.answered(res)):
            if verb == "fetch":
                _drop_failed_fetch_locks(argv)
            raise _GitNoAnswer(kind, res.stderr.strip() or f"git {verb} ended with code {res.returncode}")
        return res.returncode, res.stdout, res.stderr

def _redact_sensitive_env_assignments(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        if _CRED_SENSITIVE_ENV_KEY_RE.search(match.group(1)):
            return f"{match.group(1)}=[REDACTED]"
        return match.group(0)

    return _CRED_ENV_ASSIGN_RE.sub(repl, text)


def _apply_cred_error_patterns(text: str, patterns: Sequence[Tuple[re.Pattern[str], str]]) -> str:
    out = text
    for pat, repl in patterns:
        out = pat.sub(repl, out)
    return out


def _redact_push_credential_literal(text: str) -> str:
    """Error scrubbing rules used when validating push_credential settings (unchanged from legacy accept)."""
    out = text
    for kind, pat in _LEDGER_SENSITIVE_PATTERNS:
        if kind.startswith("secret_"):
            out = pat.sub("[REDACTED]", out)
    return _apply_cred_error_patterns(out, _CRED_ERROR_PATTERNS_LEGACY)


def _redact_error_text(text: str) -> str:
    out = text
    for kind, pat in _LEDGER_SENSITIVE_PATTERNS:
        if kind.startswith("secret_"):
            out = pat.sub("[REDACTED]", out)
    out = _apply_cred_error_patterns(out, _CRED_ERROR_PATTERNS_LEGACY)
    out = _apply_cred_error_patterns(out, _CRED_ERROR_PATTERNS_DISPLAY_EXTRA)
    out = _redact_curl_basic_auth_segments(out)
    return _redact_sensitive_env_assignments(out)


def _redact_curl_basic_auth_segments(text: str) -> str:
    def scrub_segment(match: re.Match[str]) -> str:
        return _CURL_U_BASIC_AUTH_RE.sub(r"\1\2:[REDACTED]", match.group(0))

    return _CURL_CMD_SEGMENT_RE.sub(scrub_segment, text)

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

def _normalize_matched(val: Any, pattern: re.Pattern) -> Optional[str]:
    if not isinstance(val, str):
        return None
    stripped = val.strip()
    return stripped.lower() if pattern.match(stripped) else None

def _normalize_git_sha(val: Any) -> Optional[str]:
    return _normalize_matched(val, _GIT_SHA_RE)

def _normalize_sha256(val: Any) -> Optional[str]:
    return _normalize_matched(val, _SHA256_RE)

def _is_valid_repo_name(val: Any) -> bool:
    return isinstance(val, str) and bool(_REPO_NAME_RE.match(val.strip()))

def _is_valid_push_url(val: Any) -> bool:
    """Validate an explicit trusted git push URL (never a bare remote name or ext:: helper)."""
    if not isinstance(val, str) or not val or val != val.strip() or _has_control_chars(val) or any(ch.isspace() for ch in val) or val.startswith("-") or "::" in val:
        return False
    if val.startswith(("https://", "ssh://")):
        try:
            parsed = urlparse(val)
        except ValueError:
            return False
        return bool(parsed.hostname) and bool(parsed.path and parsed.path != "/")
    if val.startswith("file:///"):
        return len(val) > len("file:///") and ".." not in val.split("/")
    return bool(_SCP_PUSH_URL_RE.match(val)) and ".." not in val.split("/") if val.startswith("git@") else False

def _is_valid_branch_name(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    stripped = val.strip()
    if not stripped or stripped != val or stripped.startswith(("-", "/")) or stripped.endswith(("/", ".", ".lock")):
        return False
    return _BRANCH_BAD_RE.search(stripped) is None

def _finite_float_or_none(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        val = float(raw)
    except OverflowError:
        return None
    return val if math.isfinite(val) else None

def validate_verify_timeout_s(raw: Any) -> Tuple[Optional[float], Optional[str]]:
    """Validate verify_timeout_s: finite positive number <= MAX_VERIFY_TIMEOUT_S; never clamped."""
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or (isinstance(raw, float) and not math.isfinite(raw))
        or raw <= 0
        or raw > MAX_VERIFY_TIMEOUT_S
    ):
        return None, f"verify_timeout_s must be a finite number in (0, {MAX_VERIFY_TIMEOUT_S:g}]"
    return float(raw), None

def _resolve_now_safe(now: Optional[float]) -> Tuple[Optional[float], Optional[str]]:
    if now is None:
        return time.time(), None
    val = _finite_float_or_none(now)
    if val is None or val < 0:
        return None, "now must be a finite non-negative number"
    return val, None

def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)

def _copy_stripped(dest: Dict[str, Any], items: Mapping[str, Any]) -> None:
    for key, val in items.items():
        if isinstance(val, str) and val.strip():
            dest[key] = val.strip()

def _build_whitelisted_event(
    event_type: str, *, timestamp: float, node: Optional[str] = None, graph: Optional[str] = None,
    repo: Optional[str] = None, node_type: Optional[str] = None, risk: Optional[str] = None,
    feature: Optional[str] = None, sample_ref: Optional[str] = None, commit: Optional[str] = None,
    sha: Optional[str] = None, diff_sha256: Optional[str] = None, reason: Optional[str] = None,
    status: Optional[str] = None, exit_code: Optional[int] = None, pr_number: Optional[int] = None,
    attempt: Optional[int] = None, fence: Optional[int] = None, family: Optional[str] = None,
    model: Optional[str] = None, rules_digest: Optional[str] = None, routing: Optional[Mapping[str, Any]] = None,
    timed_out: Optional[bool] = None, command: Optional[str] = None,
    timeout_s: Optional[float] = None, elapsed_s: Optional[float] = None,
) -> Dict[str, Any]:
    ev: Dict[str, Any] = {"type": event_type, "timestamp": timestamp}
    _copy_stripped(ev, {
        "node": node, "graph": graph, "repo": repo, "node_type": node_type, "risk": risk, "feature": feature,
        "sample_ref": sample_ref, "commit": commit, "sha": sha, "diff_sha256": diff_sha256, "reason": reason,
        "status": status, "family": family, "model": model, "rules_digest": rules_digest, "command": command,
    })
    for key, val in (("exit_code", exit_code), ("pr_number", pr_number), ("attempt", attempt), ("fence", fence)):
        if _is_strict_int(val) and (key == "exit_code" or val >= 1):
            ev[key] = val
    if _is_strict_bool(timed_out):
        ev["timed_out"] = timed_out
    to_val = _finite_float_or_none(timeout_s)
    if to_val is not None and to_val > 0:
        ev["timeout_s"] = to_val
    el_val = _finite_float_or_none(elapsed_s)
    if el_val is not None and el_val >= 0:
        ev["elapsed_s"] = el_val
    if isinstance(routing, Mapping):
        routed: Dict[str, Any] = {}
        for key in ("placement", "agent", "model", "effort", "account", "family"):
            if key not in ev:
                routed[key] = routing.get(key)
        _copy_stripped(ev, routed)
    ev = {key: val for key, val in ev.items() if key in ALLOWED_KEYS}
    validate_event(ev)
    return ev

class _LedgerReadError(Exception):
    """A failed read during a local decision, distinct from other plan or I/O failures."""

    def __init__(self, error: Exception):
        super().__init__(f"unable to read ledger: {error}")


class _LocalDecisionLedger(Ledger):
    """Tag read failures at their source while using the caller's lock and writes."""

    def __init__(self, ledger: Ledger):
        self._ledger = ledger
        self._read_error: Optional[_LedgerReadError] = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ledger, name)

    def exclusive_lock(self):
        return self._ledger.exclusive_lock()

    def append(self, event):
        return self._ledger.append(event)

    def append_many(self, events):
        return self._ledger.append_many(events)

    def read_events(self):
        # Reconciliation can suppress a failed read while recording optional usage.
        # A later successful read must not authorize this same command.
        if self._read_error is not None:
            raise self._read_error
        try:
            return self._ledger.read_events()
        except Exception as exc:
            self._read_error = _LedgerReadError(exc)
            raise self._read_error from exc


def _safe_read_ledger_events(ledger: Ledger) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Optional[str]]:
    """Read ledger events without letting LedgerError/OSError escape."""
    try:
        return ledger.read_events(), None, None
    except (LedgerError, OSError, ValueError) as exc:
        return None, "corrupt_ledger", f"unable to read ledger: {exc}"

def _fallback_fields(minimal: Dict[str, Any], keys: Tuple[str, ...], fields: Mapping[str, Any], *, per_field: bool) -> Dict[str, Any]:
    """Grow a minimal ledger event. per_field keeps each key only when that candidate validates."""
    if per_field:
        for key in keys:
            val = fields.get(key)
            if val is None:
                continue
            cand = dict(minimal)
            cand[key] = val.strip() if isinstance(val, str) else val
            try:
                validate_event(cand)
            except LedgerError:
                continue
            minimal = cand
        return minimal
    for key in keys:
        val = fields.get(key)
        if isinstance(val, str) and val.strip():
            minimal[key] = val.strip()
        elif _is_strict_int(val):
            minimal[key] = val
    return minimal

def _append_whitelisted(
    ledger: Ledger, event_type: str, *, reason: str, timestamp: float, fallback: str,
    keys: Tuple[str, ...], per_field: bool, fields: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Append a whitelisted ledger event, then a minimal fallback that never raises LedgerError."""
    safe_reason = reason.strip() if isinstance(reason, str) and reason.strip() else fallback
    try:
        ev = _build_whitelisted_event(event_type, timestamp=timestamp, reason=safe_reason, **fields)
        ledger.append(ev)
        return ev
    except LedgerError:
        pass
    except OSError:
        return None
    minimal = _fallback_fields({"type": event_type, "timestamp": timestamp, "reason": safe_reason}, keys, fields, per_field=per_field)
    try:
        validate_event(minimal)
        ledger.append(minimal)
        return minimal
    except (LedgerError, OSError):
        return None

def _record_named(ledger: Ledger, event_type: str, *, reason: str, timestamp: float, fallback: str, keys: Tuple[str, ...], per_field: bool, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return _append_whitelisted(ledger, event_type, reason=reason, timestamp=timestamp, fallback=fallback, keys=keys, per_field=per_field, fields=fields)

def _record_pr_open_failed(ledger: Ledger, *, reason: str, timestamp: float, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Record a post-push PR-open failure without voiding a prior accept (retry open-pr idempotently)."""
    return _record_named(ledger, "pr_open_failed", reason=reason, timestamp=timestamp, fallback="pr_open_failed", keys=("repo", "commit", "sha", "diff_sha256", "exit_code", "status", "node"), per_field=False, fields=kwargs)

def _ledger_command_display(command: str) -> str:
    """Redact whole shell words so a matched path prefix cannot leave a private suffix."""
    redacted = "[REDACTED]"

    def sensitive(text: str) -> bool:
        patterns = (*_LEDGER_SENSITIVE_PATTERNS, *((None, pattern) for pattern, _ in _CRED_ERROR_PATTERNS))
        return _has_control_chars(text) or any(pattern.search(text) for _, pattern in patterns)

    try:
        words = shlex.split(command)
    except ValueError:
        return redacted
    scrubbed = [redacted if sensitive(word) else shlex.quote(word) for word in words]
    display = " ".join(scrubbed) if redacted in scrubbed or sensitive(command) else command
    return display if display.strip() and not sensitive(display) else redacted

def _record_reject(ledger: Ledger, *, reason: str, timestamp: float, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Record a whitelisted reject event; falls back to minimal sanitized event so LedgerError never escapes."""
    if isinstance(command := kwargs.get("command"), str):
        kwargs["command"] = _ledger_command_display(command)
    return _record_named(
        ledger, "reject", reason=reason, timestamp=timestamp, fallback="rejected",
        keys=(
            "node", "node_type", "repo", "attempt", "fence", "commit", "sha", "diff_sha256",
            "exit_code", "status", "timed_out", "command", "timeout_s", "elapsed_s",
        ),
        per_field=True, fields=kwargs,
    )

__all__ = [name for name in globals() if not name.startswith("__")]
