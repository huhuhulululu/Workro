"""Isolated, fail-closed shadow route evaluator for Card 1 Part B.

Evaluates a single-cell Card 2 candidate (live tier L -> shadow tier M) strictly
after live routing has finalized, on deep copies of caller state, with zero side
effects on live routing, seats, quota holds, or the ledger.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import copy
from datetime import date, datetime, timezone
import fnmatch
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
from threading import local as _thread_local
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from . import plan_check, policy, route
from .schema import ALLOWED_WORK_KINDS, MAX_OBSERVED_EST_LINES, OBSERVED_WORK_KINDS

DEFAULT_SHADOW_UNTIL = "2027-01-31"
HARD_EXPIRY_DATE = date(2027, 1, 31)
DEFAULT_TIMEOUT_MS = 50.0
MAX_TIMEOUT_MS = 50.0
SHADOW_KILL_SWITCH_ENV = "WORKRO_SHADOW_ROUTE"
_ENV_DISABLED_VALUES = frozenset({"0", "false", "off", "no", "disabled"})
_MAX_SHADOW_INFLIGHT = 4
_SHADOW_SEMAPHORE = threading.BoundedSemaphore(_MAX_SHADOW_INFLIGHT)
_SHADOW_DEFER = _thread_local()
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
SHADOW_LOG_FILENAME = "shadow-route.jsonl"
SHADOW_LOG_FIELDS: Tuple[str, ...] = (
    "timestamp",
    "run_id",
    "node",
    "observed_work_kinds",
    "observed_est_lines",
    "live_tier",
    "live_lane",
    "live_model",
    "live_effort",
    "shadow_tier",
    "shadow_lane",
    "shadow_model",
    "shadow_effort",
    "would_change",
    "card2_cell_match",
    "elapsed_ms",
    "reason_code",
)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GLOB_CHARS = frozenset({"*", "?", "["})
_TEST_DIRS = frozenset({"tests", "test", "__tests__"})
_EXTRA_TEST_PATTERNS = ("test_*.*", "*_test.*", "*.test.*", "*.spec.*")
_CARD2_MIN_LINES = 41
_CARD2_MAX_LINES = 100
_PRIVACY_PATH_EXTS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".json", ".jsonl", ".md", ".txt", ".yaml", ".yml", ".toml",
    ".sh", ".bash", ".zsh", ".go", ".rs", ".java", ".c", ".h", ".cpp",
    ".sql", ".csv", ".tsv", ".pdf", ".env", ".pem", ".key", ".log",
    ".xml", ".html", ".css", ".cfg", ".ini", ".conf", ".db", ".sqlite",
    ".sqlite3", ".exe", ".dll", ".so", ".dylib", ".swift", ".rb", ".php", ".kt",
})
_COMMON_PATH_ROOTS = frozenset({
    "src", "tests", "test", "bin", "lib", "etc", "var", "tmp", "usr",
    "home", "opt", "root", "dev", "proc", "sys", "users", "library",
    "applications", "windows", "program", "docs", "scripts", "config",
    "configs", "private", "app", "pkg", "cmd", "internal",
})
_SAFE_PROVIDER_MODEL_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}/[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_WIN_DRIVE_RE = re.compile(r"(?:^|[^A-Za-z0-9])[A-Za-z]:[\\/]")
_EMAIL_LIKE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_IPV4_RE = re.compile(r"(?<![0-9.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![0-9.])")
_IPV6_CANDIDATE_RE = re.compile(r"[0-9A-Fa-f:.]{2,}")
_SSN_RE = re.compile(r"(?<![0-9A-Za-z])\d{3}-\d{2}-\d{4}(?![0-9A-Za-z])")
_BEARER_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9])bearer\s+\S+")
_JWT_RE = re.compile(r"(?:^|[^A-Za-z0-9])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]+)?")
_ACCT_HANDLE_RE = re.compile(r"(?i)(?:^|[^A-Za-z0-9])acct[-_][A-Za-z0-9._-]+")
_SECRET_PREFIXES = (
    "sk" + "-",
    "gh" + "p_",
    "gh" + "o_",
    "gh" + "u_",
    "gh" + "s_",
    "gh" + "r_",
    "github_" + "pat_",
    "AK" + "IA",
    "AI" + "za",
)
_SECRET_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:" + "|".join(re.escape(p) for p in _SECRET_PREFIXES) + r"|xo" + r"x[a-zA-Z]-)"
)
_PRIVATE_KEY_MARKER = "PRIVATE" + " KEY"
_NON_EXTENDED_NODE_KEYS = frozenset({
    "observed_work_kinds",
    "observed_est_lines",
    "files",
    "allowed_files",
    "verify",
    "verify_commands",
    "high_risk_paths",
    "state_machine_paths",
    "heavy_verify",
    "run_id",
    "rework",
    "is_rework",
    "resume_rework",
    "rework_of",
})


def _parse_iso_date(raw: Any) -> Optional[date]:
    if type(raw) is not str or not _ISO_DATE_RE.fullmatch(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_now_date(now: Any) -> Optional[date]:
    if type(now) is not str or not now:
        return None
    if _ISO_DATE_RE.fullmatch(now):
        return _parse_iso_date(now)
    dt = route._time(now)
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).date()


def _valid_positive_finite(value: Any) -> Optional[float]:
    if type(value) not in (int, float):
        return None
    val = float(value)
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def parse_shadow_config(config: Any, now: Any) -> Optional[Dict[str, Any]]:
    """Return active shadow routing config dict, or None when disabled, expired, or malformed."""
    env_toggle = os.environ.get(SHADOW_KILL_SWITCH_ENV)
    if isinstance(env_toggle, str) and env_toggle.strip().lower() in _ENV_DISABLED_VALUES:
        return None
    if not isinstance(config, Mapping):
        return None
    routing = config.get("routing")
    if isinstance(routing, Mapping) and "shadow_routing" in routing:
        raw = routing.get("shadow_routing")
    elif "shadow_routing" in config:
        raw = config.get("shadow_routing")
    else:
        return None
    if not isinstance(raw, Mapping):
        return None
    if raw.get("enabled") is not True:
        return None
    if "until" in raw:
        until_str = raw.get("until")
    else:
        until_str = DEFAULT_SHADOW_UNTIL
    until_date = _parse_iso_date(until_str)
    if until_date is None:
        return None
    now_date = _parse_now_date(now)
    effective_until = min(until_date, HARD_EXPIRY_DATE)
    if now_date is None or now_date > effective_until:
        return None
    if "timeout_ms" in raw:
        timeout_ms = _valid_positive_finite(raw.get("timeout_ms"))
        if timeout_ms is None:
            return None
        timeout_ms = min(timeout_ms, MAX_TIMEOUT_MS)
    else:
        timeout_ms = float(DEFAULT_TIMEOUT_MS)
    return {
        "enabled": True,
        "until": effective_until.isoformat(),
        "timeout_ms": timeout_ms,
    }


def is_safe_run_id(value: Any) -> bool:
    """Return True iff value is a strict scalar run identifier safe to carry into shadow logs."""
    return type(value) is str and bool(_SAFE_RUN_ID_RE.fullmatch(value))


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _looks_like_ipv6(text: str) -> bool:
    if "::" not in text and text.count(":") < 2:
        return False
    for match in _IPV6_CANDIDATE_RE.finditer(text):
        tok = match.group(0)
        if tok.count(":") < 2:
            continue
        try:
            ipaddress.IPv6Address(tok)
            return True
        except ValueError:
            continue
    return False


def _looks_like_secret_or_pii(text: str) -> bool:
    if _EMAIL_LIKE_RE.search(text):
        return True
    if _PRIVATE_KEY_MARKER in text.upper():
        return True
    if _BEARER_RE.search(text) or _JWT_RE.search(text):
        return True
    if _SECRET_PREFIX_RE.search(text):
        return True
    if _IPV4_RE.search(text) or _looks_like_ipv6(text):
        return True
    if _SSN_RE.search(text):
        return True
    if _ACCT_HANDLE_RE.search(text):
        return True
    return False


def _looks_like_secret_or_email(text: str) -> bool:
    return _looks_like_secret_or_pii(text)


def _has_path_extension(text: str) -> bool:
    low = text.lower()
    for ext in _PRIVACY_PATH_EXTS:
        if low.endswith(ext) and len(low) > len(ext):
            return True
    return False


def _looks_like_path(text: str, *, allow_provider_model: bool = False) -> bool:
    if "\\" in text or _WIN_DRIVE_RE.search(text):
        return True
    if text.startswith(("/", ".", "~")) or ".." in text:
        return True
    if _has_path_extension(text):
        return True
    if "/" in text:
        if not allow_provider_model:
            return True
        if not _SAFE_PROVIDER_MODEL_RE.fullmatch(text):
            return True
        prefix, suffix = text.split("/", 1)
        if prefix.lower() in _COMMON_PATH_ROOTS or _has_path_extension(suffix):
            return True
    return False


def _sanitize_str(
    value: Any,
    *,
    restricted_privacy: bool = True,
    allow_provider_model: bool = False,
    max_len: int = 128,
) -> Optional[str]:
    del restricted_privacy  # Unconditional redaction applies regardless of repo privacy class.
    if type(value) is not str:
        return None
    if _has_control_chars(value):
        return "[redacted]"
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        return "[redacted]"
    if _looks_like_secret_or_pii(cleaned):
        return "[redacted]"
    if _looks_like_path(cleaned, allow_provider_model=allow_provider_model):
        return "[redacted]"
    return cleaned


def _sanitize_run_id(value: Any) -> Optional[str]:
    if type(value) is not str or not value.strip():
        return None
    if not is_safe_run_id(value):
        return None
    return _sanitize_str(value, allow_provider_model=False, max_len=64)


def _safe_timestamp(now: Any) -> str:
    if type(now) is str:
        cleaned = now.strip()
        if cleaned and not _has_control_chars(cleaned) and not _looks_like_secret_or_email(cleaned):
            if _ISO_DATE_RE.fullmatch(cleaned) or route._time(cleaned) is not None:
                return cleaned
    return datetime.now(timezone.utc).isoformat()


def _legacy_policy_entry(legacy_policy: Any, repo: Optional[str]) -> Tuple[bool, bool]:
    """Return (is_phi, is_local_only) from a standalone legacy repo policy mapping."""
    if not isinstance(legacy_policy, Mapping) or repo is None:
        return False, True
    repos = legacy_policy.get("repos")
    if isinstance(repos, Mapping):
        entry = repos.get(repo)
        if policy._entry_is_phi(entry):
            return True, True
        if isinstance(entry, Mapping) and entry.get("local_only") is False:
            local_list = legacy_policy.get("local_only")
            if isinstance(local_list, (list, tuple)) and repo in local_list:
                return False, True
            return False, False
    local_list = legacy_policy.get("local_only")
    if isinstance(local_list, (list, tuple)) and repo in local_list:
        return False, True
    return False, True


def _classify_privacy(node: Any, config: Any) -> Tuple[bool, bool]:
    """Return (is_phi, is_local_only) fail-closed from node and config repo policies."""
    is_phi = False
    is_local_only = False
    repo = route._norm_str(node.get("repo")) if isinstance(node, Mapping) else None

    if isinstance(node, Mapping):
        if route._data_level_is_phi(node, config if isinstance(config, Mapping) else None):
            is_phi = True
            is_local_only = True
        if "data_level" in node:
            dl = node.get("data_level")
            if policy._is_phi_token(dl):
                is_phi = True
                is_local_only = True
            elif dl != "normal":
                is_local_only = True
        raw_data = node.get("data")
        if raw_data is not None:
            if not isinstance(raw_data, Mapping):
                is_local_only = True
            else:
                repo_class = raw_data.get("repo_class")
                if policy._is_phi_token(repo_class):
                    is_phi = True
                    is_local_only = True
                elif repo_class is not None and repo_class != "normal":
                    is_local_only = True
                if raw_data.get("task_local_only") is True:
                    is_local_only = True
                nmr = raw_data.get("no_model_read")
                if nmr is not None and nmr != []:
                    is_local_only = True

    if isinstance(config, Mapping) and ("repo_policy" in config or "legacy_repo_policy" in config):
        raw_rp = config.get("repo_policy")
        raw_lp = config.get("legacy_repo_policy")
        if isinstance(raw_rp, Mapping) and repo is not None:
            rp_repos = raw_rp.get("repos")
            if isinstance(rp_repos, Mapping) and policy._entry_is_phi(rp_repos.get(repo)):
                is_phi = True
                is_local_only = True
        if isinstance(raw_lp, Mapping) and repo is not None:
            lp_repos = raw_lp.get("repos")
            if isinstance(lp_repos, Mapping) and policy._entry_is_phi(lp_repos.get(repo)):
                is_phi = True
                is_local_only = True
        if "repo_policy" in config:
            effective_policy = route.parse_repo_policy(raw_rp, raw_lp)
            if "legacy_repo_policy" in config and raw_lp is None:
                effective_policy = None
            if effective_policy is None or repo is None:
                is_local_only = True
            elif dict(effective_policy.repos).get(repo) is not False:
                is_local_only = True
        else:
            lp_phi, lp_local = _legacy_policy_entry(raw_lp, repo)
            if lp_phi:
                is_phi = True
            if lp_local:
                is_local_only = True

    return is_phi, is_local_only


def _validate_observed_work_kinds(node: Mapping[str, Any]) -> Tuple[bool, Optional[List[str]]]:
    if "observed_work_kinds" not in node or node.get("observed_work_kinds") is None:
        return True, None
    raw = node.get("observed_work_kinds")
    if type(raw) is not list:
        return False, None
    if len(raw) == 0 or len(raw) > len(OBSERVED_WORK_KINDS):
        return False, None
    cleaned: List[str] = []
    seen = set()
    for item in raw:
        if type(item) is not str or item not in OBSERVED_WORK_KINDS or item in seen:
            return False, None
        seen.add(item)
        cleaned.append(item)
    return True, cleaned


def _validate_observed_est_lines(node: Mapping[str, Any]) -> Tuple[bool, Optional[int]]:
    if "observed_est_lines" not in node or node.get("observed_est_lines") is None:
        return True, None
    raw = node.get("observed_est_lines")
    if type(raw) is not int or raw < 0 or raw > MAX_OBSERVED_EST_LINES:
        return False, None
    return True, raw


def _compute_live_tier(node: Any, config: Any, live_result: Any) -> Optional[str]:
    if not isinstance(node, Mapping):
        return None
    node_type = route._norm_str(node.get("type"))
    try:
        stick_err, _, stick_tier = route._resolve_node_writer_stickiness(node)
    except Exception:
        stick_err, stick_tier = "err", None
    if node_type == "implement":
        try:
            base_class = route.classify_complexity(node, config if isinstance(config, Mapping) else None)
        except Exception:
            base_class = "L"
        order = route.COMPLEXITY_ORDER[base_class]
        if stick_err is None and stick_tier is not None:
            order = max(order, stick_tier)
        return route._CLASS_BY_ORDER[order]
    if stick_err is None and stick_tier is not None:
        return route._CLASS_BY_ORDER[stick_tier]
    if isinstance(live_result, Mapping):
        model = route._norm_str(live_result.get("model"))
        effort = route._norm_str(live_result.get("effort"))
        if model is not None:
            try:
                return route.model_tier_from_catalog(
                    model,
                    config if isinstance(config, Mapping) else None,
                    effort=effort,
                    task_type=node_type,
                )
            except Exception:
                return None
    return None


def _is_test_file(path: str) -> bool:
    norm = route._norm_rel_path(path)
    if norm is None:
        return True
    if route._is_test_path(norm):
        return True
    parts = norm.split("/")
    folders, name = parts[:-1], parts[-1]
    if any(folder.casefold() in _TEST_DIRS for folder in folders):
        return True
    low_name = name.lower()
    return any(fnmatch.fnmatchcase(low_name, pat) for pat in _EXTRA_TEST_PATTERNS)


def _has_glob_chars(path: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in path)


def _extract_candidate_files(node: Mapping[str, Any]) -> Tuple[bool, Optional[List[str]]]:
    raw: Any = None
    found = False
    for key in ("owned_files", "allowed_files", "files"):
        if key in node and node.get(key) is not None:
            raw = node.get(key)
            found = True
            break
    if not found or not isinstance(raw, (list, tuple)) or not raw:
        return False, None
    files: List[str] = []
    for item in raw:
        norm = route._norm_rel_path(item)
        if norm is None or not norm:
            return False, None
        files.append(norm)
    return True, files


def _extract_effective_lines(node: Mapping[str, Any], observed_est_lines: Optional[int]) -> Optional[int]:
    if observed_est_lines is not None:
        return observed_est_lines
    est_lines, est_ok = route._extract_est_lines(node)
    if est_ok and est_lines is not None:
        return est_lines
    return None


def _extract_pattern_list(raw: Any, repo: Optional[str]) -> Tuple[bool, List[str]]:
    if raw is None:
        return True, []
    if isinstance(raw, Mapping):
        if repo is None:
            return True, []
        entry = raw.get(repo)
        if entry is None:
            return True, []
        raw = entry
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return False, []
    out: List[str] = []
    for item in raw:
        norm = route._norm_str(item)
        if norm is None:
            return False, []
        out.append(norm)
    return True, out


def _collect_protected_paths(node: Mapping[str, Any], config: Any) -> Tuple[bool, List[str], List[str]]:
    """Return (valid, state_machine_paths, high_risk_paths)."""
    repo = route._norm_str(node.get("repo"))
    sm_paths_tuple, sm_ok = route._extract_state_machine_paths(config if isinstance(config, Mapping) else None)
    if not sm_ok or sm_paths_tuple is None:
        return False, [], []
    sm_paths = list(sm_paths_tuple)
    if "state_machine_paths" in node:
        node_sm_ok, node_sm = _extract_pattern_list(node.get("state_machine_paths"), repo)
        if not node_sm_ok:
            return False, [], []
        sm_paths.extend(node_sm)

    hr_paths: List[str] = []
    if isinstance(config, Mapping):
        for policy_key in ("accept_policy", "repo_policy"):
            pol = config.get(policy_key)
            if isinstance(pol, Mapping) and isinstance(pol.get("repos"), Mapping) and repo is not None:
                entry = pol["repos"].get(repo)
                if isinstance(entry, Mapping) and "high_risk_paths" in entry:
                    ok, items = _extract_pattern_list(entry.get("high_risk_paths"), None)
                    if not ok:
                        return False, [], []
                    hr_paths.extend(items)
        routing = config.get("routing")
        if isinstance(routing, Mapping) and "high_risk_paths" in routing:
            ok, items = _extract_pattern_list(routing.get("high_risk_paths"), repo)
            if not ok:
                return False, [], []
            hr_paths.extend(items)
        if "high_risk_paths" in config:
            ok, items = _extract_pattern_list(config.get("high_risk_paths"), repo)
            if not ok:
                return False, [], []
            hr_paths.extend(items)
    if "high_risk_paths" in node:
        ok, items = _extract_pattern_list(node.get("high_risk_paths"), repo)
        if not ok:
            return False, [], []
        hr_paths.extend(items)

    return True, sm_paths, hr_paths


def _hits_protected_paths(files: Sequence[str], sm_paths: Sequence[str], hr_paths: Sequence[str]) -> bool:
    for path in files:
        for pat in sm_paths:
            if route._path_matches_pattern(path, pat):
                return True
        for pat in hr_paths:
            if route._path_matches_pattern(path, pat) or plan_check.paths_conflict(path, pat):
                return True
    return False


def _is_rework_or_non_first_round(node: Mapping[str, Any], attempt: Any) -> bool:
    if type(attempt) is not int or attempt != 1:
        return True
    if "round" in node:
        rnd = node.get("round")
        if type(rnd) is not int or rnd != 1:
            return True
    for flag in ("rework", "is_rework", "resume_rework"):
        if node.get(flag) is True:
            return True
    if node.get("rework_of") is not None:
        return True
    if node.get("prior_writer_family") is not None:
        return True
    excl_fams = node.get("excluded_writer_families")
    if excl_fams is not None:
        if not isinstance(excl_fams, (list, tuple, set, frozenset)) or len(excl_fams) > 0:
            return True
    for stick_key in ("writer_stickiness", "prior_writer_stickiness"):
        stick = node.get(stick_key)
        if stick is None:
            continue
        if not isinstance(stick, Mapping):
            return True
        if stick.get("excluded_writer_families") or stick.get("min_tier") or stick.get("min_model_tier"):
            return True
    return False


def _has_heavy_verify(
    node: Mapping[str, Any],
    observed_work_kinds: Optional[Sequence[str]],
    live_result: Any,
) -> bool:
    if node.get("heavy_verify") is True:
        return True
    kinds: List[str] = []
    if observed_work_kinds:
        kinds.extend(observed_work_kinds)
    for field in ("work_kinds", "kind"):
        raw = node.get(field)
        if type(raw) is str:
            kinds.append(raw)
        elif isinstance(raw, (list, tuple, set, frozenset)):
            kinds.extend(x for x in raw if type(x) is str)
    if "host_verify" in kinds:
        return True

    from . import remote_dispatch, vm_adapter

    if any(k in vm_adapter._UNSUITABLE_TASK_KINDS for k in kinds):
        return True

    if isinstance(live_result, Mapping):
        for row in live_result.get("excluded") or ():
            if isinstance(row, Mapping) and row.get("reason") == "vm_unsuitable_verify_env":
                return True

    cmds: List[str] = list(remote_dispatch._remote_verify_commands(None, node))
    raw_verify = node.get("verify")
    if raw_verify is not None:
        if type(raw_verify) is str and raw_verify.strip():
            cmds.append(raw_verify.strip())
        elif isinstance(raw_verify, (list, tuple)):
            for item in raw_verify:
                if type(item) is not str:
                    return True
                if item.strip():
                    cmds.append(item.strip())
        else:
            return True

    if cmds:
        suitability = vm_adapter.check_vm_suitability({"type": "implement", "verify_commands": cmds})
        if not suitability.suitable:
            return True
    return False


def _check_card2_eligibility(
    node: Mapping[str, Any],
    config: Any,
    live_result: Any,
    *,
    attempt: Any,
    observed_work_kinds: Optional[List[str]],
    observed_est_lines: Optional[int],
    is_phi: bool,
    is_local_only: bool,
    live_tier: Optional[str],
) -> Tuple[bool, str, Optional[List[str]], Optional[int]]:
    """Return (card2_match, reason_code_if_not_match, files, effective_lines)."""
    if node.get("type") != "implement":
        return False, "not_card2_cell", None, None
    if _is_rework_or_non_first_round(node, attempt):
        return False, "not_card2_cell", None, None
    raw_risk = node.get("risk")
    normalized_risk = route._ROUTE_RISK_TO_EFFORT.get(raw_risk) if type(raw_risk) is str else None
    if normalized_risk != "normal":
        return False, "not_card2_cell", None, None
    if is_phi or is_local_only:
        return False, "not_card2_cell", None, None
    if observed_work_kinds is not None and "multi_file" in observed_work_kinds:
        return False, "not_card2_cell", None, None
    if _has_heavy_verify(node, observed_work_kinds, live_result):
        return False, "not_card2_cell", None, None

    files_ok, files = _extract_candidate_files(node)
    if not files_ok or not files:
        return False, "not_card2_cell", None, None
    if any(_has_glob_chars(path) for path in files):
        return False, "not_card2_cell", None, None
    source_files = [path for path in files if not _is_test_file(path)]
    if len(source_files) != 1:
        return False, "not_card2_cell", None, None

    effective_lines = _extract_effective_lines(node, observed_est_lines)
    if effective_lines is None or not (_CARD2_MIN_LINES <= effective_lines <= _CARD2_MAX_LINES):
        return False, "not_card2_cell", None, None

    prot_ok, sm_paths, hr_paths = _collect_protected_paths(node, config)
    if not prot_ok or _hits_protected_paths(files, sm_paths, hr_paths):
        return False, "not_card2_cell", None, None

    if live_tier != "L":
        return False, "live_tier_not_l", files, effective_lines

    return True, "eligible_card2_m_candidate", files, effective_lines


def _normalize_shadow_owned_files(files: Sequence[str]) -> List[str]:
    """Map Card-2-recognized non-source test files under tests/ in the shadow copy only.

    Protected-path checks have already run on the original file list. Mapping test
    files recognized by ``_is_test_file`` (such as ``*.test.*`` or ``*.spec.*``)
    under top-level ``tests/`` ensures ``route.classify_complexity`` counts the exact
    same non-test source files as Card-2 eligibility without modifying ``route.py``.
    """
    normalized: List[str] = []
    for path in files:
        if _is_test_file(path):
            first, sep, _ = path.partition("/")
            if not (sep == "/" and first.casefold() == "tests"):
                normalized.append(f"tests/{path}")
                continue
        normalized.append(path)
    return normalized


def _build_shadow_inputs(
    node: Mapping[str, Any],
    config: Any,
    snapshot: Any,
    *,
    files: List[str],
    effective_lines: int,
    observed_work_kinds: Optional[List[str]],
) -> Tuple[Dict[str, Any], Any, Any]:
    """Deep-copy inputs and coerce the shadow node cleanly onto tier M for route.route."""
    shadow_node = copy.deepcopy(dict(node))
    shadow_config = copy.deepcopy(dict(config)) if isinstance(config, Mapping) else copy.deepcopy(config)
    shadow_snapshot = copy.deepcopy(dict(snapshot)) if isinstance(snapshot, Mapping) else copy.deepcopy(snapshot)

    # Preserve non-empty verify_commands via acceptance if acceptance is absent,
    # before stripping non-_EXTENDED_NODE keys so parse_node_egress stays intact.
    if "acceptance" not in shadow_node and isinstance(shadow_node.get("verify_commands"), (list, tuple)):
        clean_cmds = [c.strip() for c in shadow_node["verify_commands"] if type(c) is str and c.strip()]
        if clean_cmds:
            shadow_node["acceptance"] = clean_cmds

    for key in _NON_EXTENDED_NODE_KEYS:
        shadow_node.pop(key, None)

    shadow_node["owned_files"] = _normalize_shadow_owned_files(files)
    shadow_node["est_lines"] = effective_lines
    if "size" in shadow_node:
        if isinstance(shadow_node["size"], Mapping):
            shadow_node["size"] = {"estimate_lines": effective_lines}
        else:
            shadow_node.pop("size", None)

    if observed_work_kinds is not None:
        route_wk = [k for k in observed_work_kinds if k in ALLOWED_WORK_KINDS and k != "multi_file"]
        if route_wk:
            shadow_node["work_kinds"] = route_wk
        else:
            shadow_node.pop("work_kinds", None)
    elif isinstance(shadow_node.get("work_kinds"), (list, tuple)):
        cleaned_wk = [k for k in shadow_node["work_kinds"] if k != "multi_file"]
        if cleaned_wk:
            shadow_node["work_kinds"] = cleaned_wk
        else:
            shadow_node.pop("work_kinds", None)

    if "kind" in shadow_node:
        raw_kind = shadow_node.get("kind")
        if raw_kind == "multi_file":
            shadow_node.pop("kind", None)
        elif isinstance(raw_kind, (list, tuple)):
            cleaned_kind = [k for k in raw_kind if k != "multi_file"]
            if cleaned_kind:
                shadow_node["kind"] = cleaned_kind
            else:
                shadow_node.pop("kind", None)

    shadow_node.pop("min_model_tier", None)
    shadow_node["min_tier"] = "M"

    if isinstance(shadow_config, dict):
        shadow_config.pop("shadow_routing", None)
        if isinstance(shadow_config.get("routing"), dict):
            shadow_config["routing"].pop("shadow_routing", None)

    return shadow_node, shadow_config, shadow_snapshot


def _make_record(
    *,
    timestamp: str,
    run_id: Optional[str],
    node_id: Optional[str],
    observed_work_kinds: Optional[List[str]],
    observed_est_lines: Optional[int],
    live_tier: Optional[str],
    live_lane: Optional[str],
    live_model: Optional[str],
    live_effort: Optional[str],
    shadow_tier: Optional[str],
    shadow_lane: Optional[str],
    shadow_model: Optional[str],
    shadow_effort: Optional[str],
    would_change: bool,
    card2_cell_match: bool,
    elapsed_ms: float,
    reason_code: str,
) -> Dict[str, Any]:
    return {
        "timestamp": timestamp,
        "run_id": run_id,
        "node": node_id,
        "observed_work_kinds": observed_work_kinds,
        "observed_est_lines": observed_est_lines,
        "live_tier": live_tier,
        "live_lane": live_lane,
        "live_model": live_model,
        "live_effort": live_effort,
        "shadow_tier": shadow_tier,
        "shadow_lane": shadow_lane,
        "shadow_model": shadow_model,
        "shadow_effort": shadow_effort,
        "would_change": bool(would_change),
        "card2_cell_match": bool(card2_cell_match),
        "elapsed_ms": elapsed_ms,
        "reason_code": reason_code,
    }


def evaluate_shadow_route(
    *,
    node: Any,
    config: Any,
    snapshot: Any,
    now: Any,
    live_result: Any,
    run_id: Optional[str] = None,
    attempt: int = 1,
    inflight_by_lane: Optional[Mapping[str, Any]] = None,
    inflight_by_plane: Optional[Mapping[str, Any]] = None,
    load_by_lane: Optional[Mapping[str, Any]] = None,
    load_by_plane: Optional[Mapping[str, Any]] = None,
    excluded_lanes: Iterable[str] = (),
    review_excluded_families: Iterable[str] = (),
    required_reviewer_families: Optional[int] = None,
    placement_constraint: Optional[str] = None,
    router: Optional[Callable[..., Dict[str, Any]]] = None,
    timeout_ms: float = DEFAULT_TIMEOUT_MS,
) -> Dict[str, Any]:
    """Pure in-memory shadow route evaluation returning a sanitized 17-field record."""
    t0 = time.monotonic()
    budget_ms = (
        min(float(timeout_ms), MAX_TIMEOUT_MS)
        if type(timeout_ms) in (int, float) and math.isfinite(float(timeout_ms)) and float(timeout_ms) >= 0.0
        else float(DEFAULT_TIMEOUT_MS)
    )

    def _ms(now_mono: Optional[float] = None) -> float:
        cur = time.monotonic() if now_mono is None else now_mono
        return round(max(0.0, (cur - t0) * 1000.0), 3)

    is_phi, is_local_only = _classify_privacy(node, config)
    timestamp = _safe_timestamp(now)
    safe_run_id = _sanitize_run_id(run_id)
    raw_node_id = node.get("id") if isinstance(node, Mapping) else None
    safe_node_id = _sanitize_str(raw_node_id, allow_provider_model=False)

    live_lane = None
    live_model = None
    live_effort = None
    if isinstance(live_result, Mapping):
        raw_lane = live_result.get("lane_id") if live_result.get("lane_id") is not None else live_result.get("lane")
        live_lane = _sanitize_str(raw_lane, allow_provider_model=False)
        live_model = _sanitize_str(live_result.get("model"), allow_provider_model=True)
        live_effort = _sanitize_str(live_result.get("effort"), allow_provider_model=False)
    live_tier = _compute_live_tier(node, config, live_result)

    def _finish(
        *,
        obs_wk: Optional[List[str]] = None,
        obs_lines: Optional[int] = None,
        shadow_tier: Optional[str] = None,
        shadow_lane: Optional[str] = None,
        shadow_model: Optional[str] = None,
        shadow_effort: Optional[str] = None,
        would_change: bool = False,
        card2_cell_match: bool = False,
        reason_code: str = "shadow_error",
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        return _make_record(
            timestamp=timestamp,
            run_id=safe_run_id,
            node_id=safe_node_id,
            observed_work_kinds=obs_wk,
            observed_est_lines=obs_lines,
            live_tier=live_tier,
            live_lane=live_lane,
            live_model=live_model,
            live_effort=live_effort,
            shadow_tier=shadow_tier,
            shadow_lane=shadow_lane,
            shadow_model=shadow_model,
            shadow_effort=shadow_effort,
            would_change=would_change,
            card2_cell_match=card2_cell_match,
            elapsed_ms=_ms(now_mono),
            reason_code=reason_code,
        )

    try:
        if budget_ms <= 0.0:
            return _finish(reason_code="shadow_timeout")

        if not isinstance(node, Mapping):
            return _finish(reason_code="shadow_error")

        obs_wk_ok, obs_wk = _validate_observed_work_kinds(node)
        obs_lines_ok, obs_lines = _validate_observed_est_lines(node)
        if not obs_wk_ok or not obs_lines_ok:
            return _finish(
                obs_wk=None,
                obs_lines=None,
                card2_cell_match=False,
                would_change=False,
                reason_code="invalid_observed_fields",
            )

        card2_match, elig_reason, files, effective_lines = _check_card2_eligibility(
            node,
            config,
            live_result,
            attempt=attempt,
            observed_work_kinds=obs_wk,
            observed_est_lines=obs_lines,
            is_phi=is_phi,
            is_local_only=is_local_only,
            live_tier=live_tier,
        )
        if not card2_match or files is None or effective_lines is None:
            return _finish(
                obs_wk=obs_wk,
                obs_lines=obs_lines,
                shadow_tier=live_tier,
                shadow_lane=live_lane,
                shadow_model=live_model,
                shadow_effort=live_effort,
                would_change=False,
                card2_cell_match=False,
                reason_code=elig_reason,
            )

        t_pre = time.monotonic()
        if (t_pre - t0) * 1000.0 > budget_ms:
            return _finish(
                obs_wk=obs_wk,
                obs_lines=obs_lines,
                card2_cell_match=True,
                would_change=False,
                reason_code="shadow_timeout",
                now_mono=t_pre,
            )

        shadow_node, shadow_config, shadow_snapshot = _build_shadow_inputs(
            node,
            config,
            snapshot,
            files=files,
            effective_lines=effective_lines,
            observed_work_kinds=obs_wk,
        )
        by_lane_copy = copy.deepcopy(dict(inflight_by_lane)) if isinstance(inflight_by_lane, Mapping) else None
        by_plane_copy = copy.deepcopy(dict(inflight_by_plane)) if isinstance(inflight_by_plane, Mapping) else None
        load_lane_copy = copy.deepcopy(dict(load_by_lane)) if isinstance(load_by_lane, Mapping) else None
        load_plane_copy = copy.deepcopy(dict(load_by_plane)) if isinstance(load_by_plane, Mapping) else None
        excluded_copy = tuple(excluded_lanes) if excluded_lanes else ()
        rev_excl_copy = tuple(review_excluded_families) if review_excluded_families else ()

        t_post_copy = time.monotonic()
        if (t_post_copy - t0) * 1000.0 > budget_ms:
            return _finish(
                obs_wk=obs_wk,
                obs_lines=obs_lines,
                card2_cell_match=True,
                would_change=False,
                reason_code="shadow_timeout",
                now_mono=t_post_copy,
            )

        router_fn = route.route if router is None else router
        route_extra_kwargs: Dict[str, Any] = {}
        if load_lane_copy is not None:
            route_extra_kwargs["load_by_lane"] = load_lane_copy
        if load_plane_copy is not None:
            route_extra_kwargs["load_by_plane"] = load_plane_copy
        shadow_res = router_fn(
            shadow_node,
            shadow_config,
            shadow_snapshot,
            now,
            inflight_by_lane=by_lane_copy,
            inflight_by_plane=by_plane_copy,
            excluded_lanes=excluded_copy,
            review_excluded_families=rev_excl_copy,
            required_reviewer_families=required_reviewer_families,
            placement_constraint=placement_constraint,
            **route_extra_kwargs,
        )

        t_post_route = time.monotonic()
        if (t_post_route - t0) * 1000.0 > budget_ms:
            return _finish(
                obs_wk=obs_wk,
                obs_lines=obs_lines,
                card2_cell_match=True,
                would_change=False,
                reason_code="shadow_timeout",
                now_mono=t_post_route,
            )

        if not isinstance(shadow_res, Mapping):
            return _finish(
                obs_wk=obs_wk,
                obs_lines=obs_lines,
                card2_cell_match=True,
                would_change=False,
                reason_code="shadow_error",
                now_mono=t_post_route,
            )

        if not shadow_res.get("placement"):
            return _finish(
                obs_wk=obs_wk,
                obs_lines=obs_lines,
                shadow_tier="M",
                shadow_lane=None,
                shadow_model=None,
                shadow_effort=None,
                would_change=False,
                card2_cell_match=True,
                reason_code="shadow_blocked",
                now_mono=t_post_route,
            )

        raw_shadow_lane = (
            shadow_res.get("lane_id") if shadow_res.get("lane_id") is not None else shadow_res.get("lane")
        )
        shadow_lane = _sanitize_str(raw_shadow_lane, allow_provider_model=False)
        shadow_model = _sanitize_str(shadow_res.get("model"), allow_provider_model=True)
        shadow_effort = _sanitize_str(shadow_res.get("effort"), allow_provider_model=False)
        would_change = (
            shadow_lane != live_lane
            or shadow_model != live_model
            or shadow_effort != live_effort
        )
        return _finish(
            obs_wk=obs_wk,
            obs_lines=obs_lines,
            shadow_tier="M",
            shadow_lane=shadow_lane,
            shadow_model=shadow_model,
            shadow_effort=shadow_effort,
            would_change=would_change,
            card2_cell_match=True,
            reason_code="eligible_card2_m_candidate",
            now_mono=t_post_route,
        )
    except Exception:
        return _finish(
            obs_wk=None,
            obs_lines=None,
            shadow_tier=None,
            shadow_lane=None,
            shadow_model=None,
            shadow_effort=None,
            would_change=False,
            card2_cell_match=False,
            reason_code="shadow_error",
        )


def append_shadow_log(state_dir: Union[str, os.PathLike], record: Mapping[str, Any]) -> Path:
    """Atomically append one sanitized 17-field JSONL line to shadow-route.jsonl with mode 0o600."""
    if not isinstance(record, Mapping):
        raise ValueError("shadow record must be a mapping")
    target_dir = Path(state_dir)
    if target_dir.is_symlink():
        raise OSError("shadow state_dir must not be a symlink")
    os.makedirs(target_dir, mode=0o700, exist_ok=True)
    if target_dir.is_symlink():
        raise OSError("shadow state_dir must not be a symlink")
    dir_st = os.lstat(str(target_dir))
    if not stat.S_ISDIR(dir_st.st_mode):
        raise OSError("shadow state_dir is not a real directory")
    log_path = target_dir / SHADOW_LOG_FILENAME
    if log_path.is_symlink():
        raise OSError("shadow log target must not be a symlink")
    projected = {field: record.get(field) for field in SHADOW_LOG_FIELDS}
    payload = (json.dumps(projected, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(log_path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("shadow log target is not a regular file")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(log_path, 0o600)
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError("short write to shadow log")
    finally:
        os.close(fd)
    return log_path


def _snapshot_node_o1(node: Any) -> Any:
    """Copy caller node safely in O(1) for oversized/invalid observed_* fields."""
    if not isinstance(node, Mapping):
        return copy.deepcopy(node)
    shallow = dict(node)
    wk_ok, obs_wk = _validate_observed_work_kinds(shallow)
    lines_ok, obs_lines = _validate_observed_est_lines(shallow)
    if not wk_ok:
        shallow["observed_work_kinds"] = "__invalid_observed_work_kinds__"
    elif obs_wk is not None:
        shallow["observed_work_kinds"] = list(obs_wk)
    if not lines_ok:
        shallow["observed_est_lines"] = -1
    elif obs_lines is not None:
        shallow["observed_est_lines"] = obs_lines
    return copy.deepcopy(shallow)


def _fast_fallback_record(
    *,
    node: Any,
    config: Any,
    now: Any,
    live_result: Any,
    run_id: Optional[str],
    reason_code: str,
    elapsed_ms: float,
) -> Dict[str, Any]:
    raw_node_id = node.get("id") if isinstance(node, Mapping) else None
    live_lane = None
    live_model = None
    live_effort = None
    if isinstance(live_result, Mapping):
        raw_lane = live_result.get("lane_id") if live_result.get("lane_id") is not None else live_result.get("lane")
        live_lane = _sanitize_str(raw_lane, allow_provider_model=False)
        live_model = _sanitize_str(live_result.get("model"), allow_provider_model=True)
        live_effort = _sanitize_str(live_result.get("effort"), allow_provider_model=False)
    obs_wk = None
    obs_lines = None
    if isinstance(node, Mapping):
        wk_ok, parsed_wk = _validate_observed_work_kinds(node)
        lines_ok, parsed_lines = _validate_observed_est_lines(node)
        if wk_ok and lines_ok:
            obs_wk, obs_lines = parsed_wk, parsed_lines
    live_tier = _compute_live_tier(node, config, live_result)
    return _make_record(
        timestamp=_safe_timestamp(now),
        run_id=_sanitize_run_id(run_id),
        node_id=_sanitize_str(raw_node_id, allow_provider_model=False),
        observed_work_kinds=obs_wk,
        observed_est_lines=obs_lines,
        live_tier=live_tier,
        live_lane=live_lane,
        live_model=live_model,
        live_effort=live_effort,
        shadow_tier=None,
        shadow_lane=None,
        shadow_model=None,
        shadow_effort=None,
        would_change=False,
        card2_cell_match=False,
        elapsed_ms=round(max(0.0, elapsed_ms), 3),
        reason_code=reason_code,
    )


def maybe_run_shadow_route(
    *,
    node: Any,
    config: Any,
    snapshot: Any,
    now: Any,
    live_result: Any,
    state_dir: Optional[Union[str, os.PathLike]] = None,
    run_id: Optional[str] = None,
    attempt: int = 1,
    inflight_by_lane: Optional[Mapping[str, Any]] = None,
    inflight_by_plane: Optional[Mapping[str, Any]] = None,
    load_by_lane: Optional[Mapping[str, Any]] = None,
    load_by_plane: Optional[Mapping[str, Any]] = None,
    excluded_lanes: Iterable[str] = (),
    review_excluded_families: Iterable[str] = (),
    required_reviewer_families: Optional[int] = None,
    placement_constraint: Optional[str] = None,
    router: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Run shadow route evaluation under a preemptive wall-clock budget; never raises or alters live routing."""
    try:
        shadow_cfg = parse_shadow_config(config, now)
        if shadow_cfg is None:
            return None
        t0 = time.perf_counter()
        budget_ms = shadow_cfg["timeout_ms"]

        if not _SHADOW_SEMAPHORE.acquire(blocking=False):
            busy_rec = _fast_fallback_record(
                node=node,
                config=config,
                now=now,
                live_result=live_result,
                run_id=run_id,
                reason_code="shadow_busy",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
            if state_dir is not None:
                try:
                    append_shadow_log(state_dir, busy_rec)
                except Exception:
                    pass
            return busy_rec

        worker_started = False
        try:
            node_copy = _snapshot_node_o1(node)
            config_copy = copy.deepcopy(dict(config)) if isinstance(config, Mapping) else copy.deepcopy(config)
            snapshot_copy = copy.deepcopy(dict(snapshot)) if isinstance(snapshot, Mapping) else copy.deepcopy(snapshot)
            live_result_copy = copy.deepcopy(dict(live_result)) if isinstance(live_result, Mapping) else copy.deepcopy(live_result)
            by_lane_copy = copy.deepcopy(dict(inflight_by_lane)) if isinstance(inflight_by_lane, Mapping) else None
            by_plane_copy = copy.deepcopy(dict(inflight_by_plane)) if isinstance(inflight_by_plane, Mapping) else None
            load_lane_copy = copy.deepcopy(dict(load_by_lane)) if isinstance(load_by_lane, Mapping) else None
            load_plane_copy = copy.deepcopy(dict(load_by_plane)) if isinstance(load_by_plane, Mapping) else None
            excluded_copy = tuple(excluded_lanes) if excluded_lanes else ()
            rev_excl_copy = tuple(review_excluded_families) if review_excluded_families else ()

            done_event = threading.Event()
            log_lock = threading.Lock()
            outcome_claimed = {"claimed": False}
            result_box: Dict[str, Any] = {}

            def _worker() -> None:
                try:
                    rec = evaluate_shadow_route(
                        node=node_copy,
                        config=config_copy,
                        snapshot=snapshot_copy,
                        now=now,
                        live_result=live_result_copy,
                        run_id=run_id,
                        attempt=attempt,
                        inflight_by_lane=by_lane_copy,
                        inflight_by_plane=by_plane_copy,
                        load_by_lane=load_lane_copy,
                        load_by_plane=load_plane_copy,
                        excluded_lanes=excluded_copy,
                        review_excluded_families=rev_excl_copy,
                        required_reviewer_families=required_reviewer_families,
                        placement_constraint=placement_constraint,
                        router=router,
                        timeout_ms=budget_ms,
                    )
                    with log_lock:
                        if not outcome_claimed["claimed"]:
                            outcome_claimed["claimed"] = True
                            result_box["record"] = rec
                except Exception:
                    with log_lock:
                        if not outcome_claimed["claimed"]:
                            outcome_claimed["claimed"] = True
                            result_box["error"] = True
                finally:
                    done_event.set()
                    _SHADOW_SEMAPHORE.release()

            worker = threading.Thread(target=_worker, name="workro-shadow-route", daemon=True)
            worker.start()
            worker_started = True
        finally:
            if not worker_started:
                _SHADOW_SEMAPHORE.release()

        remaining_s = max(0.0, (budget_ms / 1000.0) - (time.perf_counter() - t0))
        done_event.wait(timeout=remaining_s)

        record: Optional[Dict[str, Any]] = None
        with log_lock:
            if "record" in result_box:
                record = result_box["record"]
            elif result_box.get("error"):
                return None
            else:
                outcome_claimed["claimed"] = True
                record = _fast_fallback_record(
                    node=node_copy,
                    config=config_copy,
                    now=now,
                    live_result=live_result_copy,
                    run_id=run_id,
                    reason_code="shadow_timeout",
                    elapsed_ms=max(budget_ms, (time.perf_counter() - t0) * 1000.0),
                )

        if state_dir is not None and record is not None:
            try:
                append_shadow_log(state_dir, record)
            except Exception:
                pass
        return record
    except Exception:
        return None


@contextmanager
def defer_shadow_routes(queue: List[Dict[str, Any]], *, state_dir: Optional[str] = None):
    """Collect post-route shadow invocations in ``queue`` so they run outside a held lock."""
    prev_queue = getattr(_SHADOW_DEFER, "queue", None)
    prev_state_dir = getattr(_SHADOW_DEFER, "state_dir", None)
    _SHADOW_DEFER.queue = queue
    _SHADOW_DEFER.state_dir = state_dir
    try:
        yield queue
    finally:
        _SHADOW_DEFER.queue = prev_queue
        _SHADOW_DEFER.state_dir = prev_state_dir


def flush_deferred_shadow_routes(queue: Sequence[Mapping[str, Any]]) -> None:
    """Execute deferred shadow route evaluations strictly outside the ledger lock."""
    for item in queue:
        try:
            maybe_run_shadow_route(**item)
        except Exception:
            pass


@contextmanager
def deferred_shadow_after_lock(lock_cm: Any, *, state_dir: Optional[str] = None):
    """Hold ``lock_cm`` during routing, deferring shadow evaluation until after the lock releases."""
    queue: List[Dict[str, Any]] = []
    try:
        with lock_cm, defer_shadow_routes(queue, state_dir=state_dir):
            yield
    finally:
        if queue:
            flush_deferred_shadow_routes(queue)


def submit_or_defer_shadow_route(kwargs: Mapping[str, Any]) -> None:
    """Queue shadow route kwargs when inside ``defer_shadow_routes``, else run immediately."""
    defer_queue = getattr(_SHADOW_DEFER, "queue", None)
    payload = dict(kwargs)
    if not payload.get("state_dir"):
        payload["state_dir"] = getattr(_SHADOW_DEFER, "state_dir", None)
    if isinstance(defer_queue, list):
        defer_queue.append(payload)
    else:
        maybe_run_shadow_route(**payload)
