"""VM writer configuration, verify commands and base tarballs."""

from __future__ import annotations

from collections.abc import Sequence
import gzip
from ipaddress import IPv6Address
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, Union
from urllib.parse import urlsplit

from . import sys_io
from .model_lineage import infer_family_from_model
from .policy import read_config_object
from .types import VALID_FAMILIES, is_group_launch_model, valid_launch_model
from .vm_keyscan import MIN_KEY_BYTES

PathLikeStr = Union[str, os.PathLike]

DEFAULT_TARBALL_TIMEOUT_S: float = 60.0
MAX_TARBALL_TIMEOUT_S: float = 300.0
_TARBALL_REAP_WAIT_S: float = 1.0

VM_WRITER_IDENTITY_MISSING: str = "vm_writer_identity_missing"
VM_WRITER_IDENTITY_MISMATCH: str = "vm_writer_identity_mismatch"
VM_WRITER_MODEL_NOT_ALLOWED: str = "vm_writer_model_not_allowed"

_VALID_WRITER_FAMILIES = VALID_FAMILIES
_FORBIDDEN_MODEL_ALIASES = frozenset({"auto", "fast", "default", "inherit"})
_WRITER_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,255}$")
_VENDOR_PREFIX_TO_FAMILY: Dict[str, str] = {
    "openai": "openai",
    "codex": "openai",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "google": "google",
    "gemini": "google",
    "xai": "xai",
    "x-ai": "xai",
    "grok": "xai",
    "cursor": "cursor",
    "deepseek": "deepseek",
}
_CANONICAL_MODEL_ALIASES: Dict[Tuple[str, str], str] = {
    ("xai", "grok-4.7-build"): "grok-4.7",
}
_EXECUTION_EVENT_TYPES = frozenset({"assistant", "result", "response"})


class _JsonPairs(list):
    """Distinct list wrapper for JSON object key/value pairs preserving duplicate keys."""

_GZIP_MAGIC = b"\x1f\x8b"
_MAX_SYMLINK_TARGET_BYTES = 65536
_SYS_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
_TREE_MODES: Dict[str, Tuple[str, bytes, int]] = {
    "040000": ("tree", tarfile.DIRTYPE, 0o755),
    "100644": ("blob", tarfile.REGTYPE, 0o644),
    "100664": ("blob", tarfile.REGTYPE, 0o644),
    "100755": ("blob", tarfile.REGTYPE, 0o755),
    "120000": ("blob", tarfile.SYMTYPE, 0o777),
    "160000": ("commit", tarfile.DIRTYPE, 0o755),
}
_HEX_CHARS = frozenset("0123456789abcdef")
_FAIL_FAST_GUARD = (
    '__workro_rc=$?; if [ "$__workro_rc" -ne 0 ]; then exit "$__workro_rc"; fi'
)
_GIT_ISOLATION_ENV: Dict[str, str] = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "LANG": "C",
    "LC_ALL": "C",
}


class VMWriterConfig(NamedTuple):
    key_file: str
    gateway_base_url: str
    model: str
    claude_sha256_prefix: str
    claude_version: str
    image: str


def normalize_vm_writer_family(family: Any) -> Optional[str]:
    """Return canonical lowercase family name or None when invalid/unknown."""
    if type(family) is not str:
        return None
    cleaned = family.strip().lower()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        return None
    return cleaned if cleaned in _VALID_WRITER_FAMILIES else None


def _has_conflicting_vendor_prefix(model: Any) -> bool:
    """Return True when a slash-prefixed model has a vendor segment conflicting with model family."""
    if type(model) is not str:
        return False
    raw = model.strip()
    if not raw or "/" not in raw or not _WRITER_MODEL_RE.fullmatch(raw):
        return False
    parts = raw.lower().split("/")
    if any(not part for part in parts):
        return False
    vendor_families = [
        _VENDOR_PREFIX_TO_FAMILY[part]
        for part in parts[:-1]
        if part in _VENDOR_PREFIX_TO_FAMILY
    ]
    if not vendor_families:
        return False
    if len(set(vendor_families)) > 1:
        return True
    tail_family = infer_family_from_model(parts[-1])
    return tail_family is not None and tail_family != vendor_families[0]


def _strip_vm_writer_model(model: Any) -> Optional[str]:
    """Normalize a VM writer model ID with vendor-prefix stripping, before controlled aliases."""
    if type(model) is not str:
        return None
    raw = model.strip()
    if not raw or not _WRITER_MODEL_RE.fullmatch(raw):
        return None
    lowered = raw.lower()
    if lowered in _FORBIDDEN_MODEL_ALIASES:
        return None
    if "/" not in lowered:
        return lowered
    parts = lowered.split("/")
    if any(not part for part in parts):
        return None
    if parts[-1] in _FORBIDDEN_MODEL_ALIASES:
        return None
    if _has_conflicting_vendor_prefix(lowered):
        return None
    if len(parts) == 2 and parts[0] in _VENDOR_PREFIX_TO_FAMILY:
        prefix_family = _VENDOR_PREFIX_TO_FAMILY[parts[0]]
        bare = parts[1]
        if not _WRITER_MODEL_RE.fullmatch(bare):
            return None
        bare_family = infer_family_from_model(bare)
        if bare_family is not None:
            return bare if bare_family == prefix_family else None
        return f"{prefix_family}/{bare}"
    return lowered


def _canonicalize_vm_writer_model(stripped: str, inferred_family: Optional[str]) -> str:
    if inferred_family is not None:
        return _CANONICAL_MODEL_ALIASES.get((inferred_family, stripped), stripped)
    return stripped


def normalize_vm_writer_model(model: Any) -> Optional[str]:
    """Normalize a VM writer model ID with canonical single leading vendor-prefix stripping
    and closed controlled alias mapping.

    Rejects empty/control/whitespace tokens, forbidden aliases (auto/fast/default/inherit),
    empty path segments, and conflicting vendor prefixes (e.g. ``anthropic/gpt-6.3-astra``).
    """
    stripped = _strip_vm_writer_model(model)
    if stripped is None:
        return None
    inferred_family = infer_family_from_model(stripped)
    return _canonicalize_vm_writer_model(stripped, inferred_family)


def _valid_writer_url(value: str) -> bool:
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.port == 0 or url.netloc.endswith(":") or re.search(r"[\s\\?#]", value)):
        return False
    if url.netloc.startswith("["):
        IPv6Address(url.hostname)
        return re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?", url.netloc) is not None
    return all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
               for label in url.hostname.split("."))


def _read_allowed_models(cfg: VMWriterConfig, key_stat: os.stat_result) -> Optional[List[str]]:
    """Read the sibling cache as one model per line or a JSON list of names."""
    path = cfg.key_file + ".models"
    cache_stat = os.lstat(path)
    if not stat.S_ISREG(cache_stat.st_mode) or os.path.samestat(cache_stat, key_stat):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(os.fstat(fd), cache_stat):
            return None
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        return None
    text = data.decode("utf-8")
    if text.lstrip().startswith(("[", "{")):
        models = json.loads(text)
        if not (isinstance(models, list) and all(type(m) is str for m in models)):
            return None
        return list(models)
    return text.splitlines()


def _match_model_in_allowlist(
    raw_model: str,
    norm_model: str,
    norm_family: str,
    allowed_models: Sequence[str],
) -> Optional[str]:
    """Deterministically resolve a model against allowlist: exact > non-aliased > controlled alias."""
    non_aliased_matches: List[str] = []
    aliased_matches: List[str] = []
    for candidate in allowed_models:
        if type(candidate) is not str or not candidate or candidate != candidate.strip():
            continue
        if not _WRITER_MODEL_RE.fullmatch(candidate):
            continue
        stripped = _strip_vm_writer_model(candidate)
        if stripped is None:
            continue
        cand_family = infer_family_from_model(candidate)
        if cand_family != norm_family:
            continue
        cand_canon = _canonicalize_vm_writer_model(stripped, cand_family)
        if cand_canon != norm_model:
            continue
        if candidate == raw_model:
            return candidate
        if stripped == cand_canon:
            non_aliased_matches.append(candidate)
        else:
            aliased_matches.append(candidate)
    if non_aliased_matches:
        return min(non_aliased_matches, key=lambda c: ("/" in c, c))
    if aliased_matches:
        return min(aliased_matches, key=lambda c: ("/" in c, c))
    return None


def _resolve_config_model_in_allowlist(
    cfg_model: str,
    allowed_models: Sequence[str],
) -> Optional[str]:
    """Return the matching allowlist entry for cfg.model, or None if not allowed.

    Rejects spoofed cross-family vendor prefixes (e.g. ``anthropic/gpt-6.3-astra``)
    even if present verbatim, prefers an exact allowlist match, then non-aliased
    canonical matches, and finally controlled alias matches.
    """
    if type(cfg_model) is not str or not cfg_model or cfg_model != cfg_model.strip():
        return None
    if _has_conflicting_vendor_prefix(cfg_model):
        return None
    if cfg_model in allowed_models:
        return cfg_model
    norm_cfg = normalize_vm_writer_model(cfg_model)
    cfg_family = infer_family_from_model(cfg_model)
    if norm_cfg is None or cfg_family is None:
        return None
    return _match_model_in_allowlist(cfg_model, norm_cfg, cfg_family, allowed_models)


def _model_allowed(cfg: VMWriterConfig, key_stat: os.stat_result) -> bool:
    models = _read_allowed_models(cfg, key_stat)
    return models is not None and _resolve_config_model_in_allowlist(cfg.model, models) is not None


def resolve_vm_writer_model(
    cfg: VMWriterConfig,
    expected_model: Optional[str],
    expected_family: Optional[str] = None,
    *,
    allowed_models: Optional[Sequence[str]] = None,
    launch_model: Optional[str] = None,
    expected_launch_group: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve router-selected model/family against the `.models` allowlist.

    Returns ``(launch_model, None)`` selecting the exact allowlisted model string
    that canonically matches ``expected_model`` (preferring an exact string match),
    or ``(None, reason_code)`` when the expected identity is missing, inconsistent,
    or not servable by the configured allowlist.
    """
    if type(expected_model) is not str or not expected_model.strip():
        return None, VM_WRITER_IDENTITY_MISSING
    raw_expected = expected_model.strip()
    norm_expected = normalize_vm_writer_model(raw_expected)
    if norm_expected is None:
        if _has_conflicting_vendor_prefix(raw_expected):
            return None, VM_WRITER_IDENTITY_MISMATCH
        return None, VM_WRITER_IDENTITY_MISSING
    inferred_family = infer_family_from_model(raw_expected)
    if inferred_family is None:
        return None, VM_WRITER_IDENTITY_MISSING
    if expected_family is not None:
        norm_family = normalize_vm_writer_family(expected_family)
        if norm_family is None:
            return None, VM_WRITER_IDENTITY_MISSING
        if norm_family != inferred_family:
            return None, VM_WRITER_IDENTITY_MISMATCH
    else:
        norm_family = inferred_family

    models: Optional[Sequence[str]] = allowed_models
    if models is None:
        try:
            key_stat = os.lstat(cfg.key_file)
            models = _read_allowed_models(cfg, key_stat)
        except (ValueError, OSError, RecursionError):
            return None, VM_WRITER_MODEL_NOT_ALLOWED
    if models is None:
        return None, VM_WRITER_MODEL_NOT_ALLOWED

    if expected_launch_group is not None:
        if (
            not is_group_launch_model(expected_launch_group)
            or launch_model is None
            or type(launch_model) is not str
            or launch_model != expected_launch_group
        ):
            return None, VM_WRITER_MODEL_NOT_ALLOWED

    if launch_model is not None:
        if (
            type(launch_model) is not str
            or not launch_model
            or launch_model != launch_model.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in launch_model)
        ):
            return None, VM_WRITER_MODEL_NOT_ALLOWED
        allowed_groups = frozenset({expected_launch_group}) if expected_launch_group is not None else None
        if not valid_launch_model(launch_model, raw_expected, allowed_groups=allowed_groups):
            return None, VM_WRITER_MODEL_NOT_ALLOWED
        if launch_model.startswith("group/"):
            if is_group_launch_model(launch_model) and any(type(m) is str and m == launch_model for m in models):
                return launch_model, None
            return None, VM_WRITER_MODEL_NOT_ALLOWED
        if _has_conflicting_vendor_prefix(launch_model):
            return None, VM_WRITER_MODEL_NOT_ALLOWED
        norm_launch = normalize_vm_writer_model(launch_model)
        launch_family = infer_family_from_model(launch_model)
        if norm_launch != norm_expected or launch_family != norm_family:
            return None, VM_WRITER_MODEL_NOT_ALLOWED
        if any(type(m) is str and m == launch_model for m in models):
            return launch_model, None
        return None, VM_WRITER_MODEL_NOT_ALLOWED

    matched = _match_model_in_allowlist(raw_expected, norm_expected, norm_family, models)
    if matched is not None:
        return matched, None
    return None, VM_WRITER_MODEL_NOT_ALLOWED


def build_vm_writer_launch_argv(
    cli_path: str,
    cfg: VMWriterConfig,
    max_turns: str,
    *,
    json_output: bool = False,
) -> List[str]:
    """Build the VM writer CLI invocation argv using ``cfg.model``."""
    argv = [
        cli_path,
        "-p",
        "--model",
        cfg.model,
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        "acceptEdits",
        "--no-session-persistence",
    ]
    if json_output:
        argv.extend(["--output-format", "stream-json", "--verbose"])
    return argv


def verify_vm_writer_identity(
    *,
    expected_model: Any,
    expected_family: Any,
    actual_model: Any,
    actual_family: Any,
) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Strictly verify actual VM writer (model, family) against routed expectations.

    Returns ``(ok, reason_code, canon_actual_model, canon_actual_family)``.
    Never fabricates or falls back to expected values; fails closed with
    ``vm_writer_identity_missing`` or ``vm_writer_identity_mismatch``.
    """
    if type(expected_model) is not str or not expected_model.strip():
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    if type(expected_family) is not str or not expected_family.strip():
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    exp_family = normalize_vm_writer_family(expected_family)
    if exp_family is None:
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    exp_model = normalize_vm_writer_model(expected_model)
    if exp_model is None:
        if _has_conflicting_vendor_prefix(expected_model):
            return False, VM_WRITER_IDENTITY_MISMATCH, None, None
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    exp_inferred = infer_family_from_model(expected_model)
    if exp_inferred is None:
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    if exp_inferred != exp_family:
        return False, VM_WRITER_IDENTITY_MISMATCH, None, None

    if type(actual_model) is not str or not actual_model.strip():
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    if type(actual_family) is not str or not actual_family.strip():
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    act_family = normalize_vm_writer_family(actual_family)
    act_model = normalize_vm_writer_model(actual_model)
    if act_model is None:
        if _has_conflicting_vendor_prefix(actual_model):
            return False, VM_WRITER_IDENTITY_MISMATCH, None, act_family
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    act_inferred = infer_family_from_model(actual_model)
    if act_family is None or act_inferred is None:
        return False, VM_WRITER_IDENTITY_MISSING, None, None
    if act_family != act_inferred:
        return False, VM_WRITER_IDENTITY_MISMATCH, act_model, act_inferred
    if act_model != exp_model or act_family != exp_family:
        return False, VM_WRITER_IDENTITY_MISMATCH, act_model, act_family
    return True, None, act_model, act_family


def _record_receipt_field(
    bucket: List[str],
    value: Any,
    cap_len: int,
    overflow: List[bool],
    *,
    strip: bool = True,
) -> None:
    if type(value) is str:
        cleaned = value.strip() if strip else value
        item = cleaned if len(cleaned) <= cap_len else ""
    else:
        item = ""
    if item not in bucket:
        if len(bucket) < 16:
            bucket.append(item)
        else:
            overflow[0] = True


def _extract_all_receipt_fields(
    obj: _JsonPairs,
    models: List[str],
    families: List[str],
    overflow: List[bool],
    *,
    include_top_model: bool,
    event_type: Optional[str] = None,
    allow_assistant: bool = False,
    assistant_seen: Optional[List[bool]] = None,
    conflict: Optional[List[bool]] = None,
    result_usage_models: Optional[List[str]] = None,
) -> None:
    for k, v in obj:
        if k == "message" and type(v) is _JsonPairs:
            roles = [mv for mk, mv in v if mk == "role"]
            has_non_assistant_role = any(r != "assistant" for r in roles)
            msg_is_assistant = False
            if allow_assistant:
                if has_non_assistant_role:
                    if (event_type == "assistant" or len(roles) > 1) and conflict is not None:
                        conflict[0] = True
                elif event_type == "assistant" or len(roles) > 0:
                    msg_is_assistant = True
            for mk, mv in v:
                if mk in ("actual_model", "served_model", "model"):
                    _record_receipt_field(models, mv, 256, overflow)
                    if (
                        mk == "model"
                        and msg_is_assistant
                        and assistant_seen is not None
                        and type(mv) is str
                        and 0 < len(mv.strip()) <= 256
                    ):
                        assistant_seen[0] = True
                elif mk in ("actual_family", "family"):
                    _record_receipt_field(families, mv, 64, overflow)
        elif k == "modelUsage" and type(v) is _JsonPairs:
            for uk, _uv in v:
                if result_usage_models is not None:
                    _record_receipt_field(result_usage_models, uk, 256, overflow, strip=False)
                else:
                    _record_receipt_field(models, uk, 256, overflow)
        elif k in ("actual_model", "served_model"):
            _record_receipt_field(models, v, 256, overflow)
        elif include_top_model and k == "model":
            _record_receipt_field(models, v, 256, overflow)
        elif k in ("actual_family", "family"):
            _record_receipt_field(families, v, 64, overflow)


def _extract_receipt_fields_from_pairs(
    obj: Any,
    models: List[str],
    families: List[str],
    overflow: List[bool],
    conflict: List[bool],
    assistant_seen: List[bool],
    result_usage_models: Optional[List[str]] = None,
) -> None:
    """Extract execution-outcome identity fields from a parsed _JsonPairs object.

    Preserves duplicate JSON keys, ignores pure system/init or non-execution events,
    tracks whether at least one assistant event (type=="assistant" or message.role=="assistant")
    carried a valid gateway message.model, extracts execution evidence even on
    subtype-without-type objects (e.g. subtype="success") for conflict detection,
    and marks duplicate/conflicting type keys as fail-closed conflicts rather than dropping them.
    """
    if type(obj) is not _JsonPairs:
        return
    types = [v for k, v in obj if k == "type"]
    subtypes = [v for k, v in obj if k == "subtype"]
    has_init = any(s == "init" for s in subtypes)
    has_exec_field = any(
        k in ("actual_model", "served_model")
        or (k == "modelUsage" and type(v) is _JsonPairs and len(v) > 0)
        or (
            k == "message"
            and type(v) is _JsonPairs
            and any(mk in ("actual_model", "served_model", "model") for mk, _mv in v)
        )
        for k, v in obj
    )
    if types:
        if len(types) == 1 and types[0] == "system" and not has_exec_field:
            return
        if len(types) > 1:
            conflict[0] = True
            _extract_all_receipt_fields(obj, models, families, overflow, include_top_model=True)
            return
        event_type = types[0]
        if type(event_type) is str and event_type in _EXECUTION_EVENT_TYPES:
            if has_init:
                if has_exec_field:
                    conflict[0] = True
                    _extract_all_receipt_fields(obj, models, families, overflow, include_top_model=True)
                return
            _extract_all_receipt_fields(
                obj,
                models,
                families,
                overflow,
                include_top_model=event_type in ("result", "response"),
                event_type=event_type,
                allow_assistant=(event_type in ("assistant", "response")),
                assistant_seen=assistant_seen,
                conflict=conflict,
                result_usage_models=result_usage_models if event_type == "result" else None,
            )
            return
        if has_exec_field:
            conflict[0] = True
            _extract_all_receipt_fields(obj, models, families, overflow, include_top_model=True)
        return
    if has_init:
        if has_exec_field:
            conflict[0] = True
            _extract_all_receipt_fields(obj, models, families, overflow, include_top_model=True)
        return
    if not has_exec_field:
        return
    _extract_all_receipt_fields(
        obj,
        models,
        families,
        overflow,
        include_top_model=False,
        event_type=None,
        allow_assistant=(not subtypes),
        assistant_seen=assistant_seen,
        conflict=conflict,
    )


def extract_vm_writer_receipt_identity(
    raw_output: Union[str, bytes],
    *,
    expected_launch_model: Optional[str] = None,
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Extract raw observed execution model/family values from JSON or NDJSON writer output.

    Uses ``object_pairs_hook`` so duplicate JSON keys are never silently overwritten,
    ignores pure ``system``/``init`` and unstructured diagnostic text, requires at least
    one assistant event (``type == "assistant"`` or ``message.role == "assistant"``) with
    a valid gateway ``message.model`` before identity can pass (never accepting
    ``result.modelUsage`` or top-level ``result.model``/``actual_model`` alone), preserves
    conflict detection across assistant and result/subtype records, and fails closed if any
    JSON object line is truncated/malformed, overflows, or contains conflicting duplicate keys.
    """
    if isinstance(raw_output, (bytes, bytearray)):
        text = raw_output.decode("utf-8", errors="replace")
    elif isinstance(raw_output, str):
        text = raw_output
    else:
        return (), ()
    models: List[str] = []
    result_usage_models: List[str] = []
    families: List[str] = []
    overflow: List[bool] = [False]
    conflict: List[bool] = [False]
    assistant_seen: List[bool] = [False]
    bad_json_line = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        if not line.endswith("}"):
            bad_json_line = True
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_JsonPairs)
        except (ValueError, RecursionError):
            bad_json_line = True
            continue
        _extract_receipt_fields_from_pairs(
            obj, models, families, overflow, conflict, assistant_seen, result_usage_models,
        )
    if bad_json_line:
        stripped = text.strip()
        parsed_single = False
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                doc = json.loads(stripped, object_pairs_hook=_JsonPairs)
            except (ValueError, RecursionError):
                doc = None
            if type(doc) is _JsonPairs:
                models.clear()
                result_usage_models.clear()
                families.clear()
                overflow[0] = False
                conflict[0] = False
                assistant_seen[0] = False
                _extract_receipt_fields_from_pairs(
                    doc, models, families, overflow, conflict, assistant_seen, result_usage_models,
                )
                parsed_single = True
        if not parsed_single:
            return (), ()
    can_exempt = (
        not conflict[0]
        and not overflow[0]
        and assistant_seen[0]
        and bool(models)
        and is_group_launch_model(expected_launch_model)
    )
    combined_models: List[str] = list(models)
    for raw_uk in result_usage_models:
        if can_exempt and type(raw_uk) is str and raw_uk == expected_launch_model:
            continue
        if raw_uk not in combined_models:
            combined_models.append(raw_uk)
    if len(combined_models) > 16:
        return (), ()
    if overflow[0]:
        return (), ()
    if conflict[0] or not assistant_seen[0]:
        _, _, err = resolve_vm_writer_observed_identity(combined_models, families)
        if err is None:
            return (), ()
    return tuple(combined_models), tuple(families)


def resolve_vm_writer_observed_identity(
    observed_models: Sequence[Any],
    observed_families: Sequence[Any] = (),
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Collapse observed model/family receipt values into one verified pair or a fail-closed reason."""
    if not observed_models:
        return None, None, VM_WRITER_IDENTITY_MISSING
    canon_models: List[str] = []
    inferred_families: List[str] = []
    for raw_model in observed_models:
        if type(raw_model) is not str or not raw_model.strip():
            return None, None, VM_WRITER_IDENTITY_MISSING
        norm_model = normalize_vm_writer_model(raw_model)
        if norm_model is None:
            if _has_conflicting_vendor_prefix(raw_model):
                return None, None, VM_WRITER_IDENTITY_MISMATCH
            return None, None, VM_WRITER_IDENTITY_MISSING
        inferred = infer_family_from_model(raw_model)
        if inferred is None:
            return None, None, VM_WRITER_IDENTITY_MISSING
        if norm_model not in canon_models:
            canon_models.append(norm_model)
        if inferred not in inferred_families:
            inferred_families.append(inferred)
    if len(canon_models) != 1 or len(inferred_families) != 1:
        return None, None, VM_WRITER_IDENTITY_MISMATCH
    canon_model = canon_models[0]
    inferred_family = inferred_families[0]

    if observed_families:
        for raw_family in observed_families:
            if type(raw_family) is not str or not raw_family.strip():
                return None, None, VM_WRITER_IDENTITY_MISSING
            norm_family = normalize_vm_writer_family(raw_family)
            if norm_family is None:
                return None, None, VM_WRITER_IDENTITY_MISSING
            if norm_family != inferred_family:
                return canon_model, inferred_family, VM_WRITER_IDENTITY_MISMATCH
    return canon_model, inferred_family, None


def load_vm_writer_config(
    config_dir: Path,
    repo: Optional[str] = None,
    *,
    expected_model: Optional[str] = None,
    expected_family: Optional[str] = None,
    require_expected: bool = False,
    launch_model: Optional[str] = None,
    expected_launch_group: Optional[str] = None,
) -> VMWriterConfig:
    """Check operator policy and file metadata without opening the credential."""
    # The adapter imports this loader, so defer importing its image validator.
    from .vm_adapter import valid_vm_image

    path = config_dir / "vm-writer.json"
    try:
        if repo and path.resolve().is_relative_to(Path(repo).resolve()):
            raise ValueError
        doc = read_config_object(path)
    except (ValueError, OSError, RuntimeError):
        raise ValueError("vm_writer_config_invalid") from None
    if not valid_vm_image(doc.get("image")):
        raise ValueError("vm_writer_image_invalid")
    try:
        if set(doc) != set(VMWriterConfig._fields) or not all(
            type(v) is str and v and v == v.strip() and v.isprintable() for v in doc.values()
        ):
            raise ValueError
        cfg = VMWriterConfig(**doc)
        if (not _valid_writer_url(cfg.gateway_base_url)
                or not _WRITER_MODEL_RE.fullmatch(cfg.model)
                or not re.fullmatch(r"[0-9a-fA-F]{1,64}", cfg.claude_sha256_prefix)):
            raise ValueError
    except (ValueError, OSError, RuntimeError):
        raise ValueError("vm_writer_config_invalid") from None
    try:
        key = Path(cfg.key_file)
        if (not key.is_absolute() or ".ssh" in key.parts or str(key.resolve(strict=True)) != cfg.key_file
                or (repo and key.is_relative_to(Path(repo).resolve()))):
            raise ValueError
        st = key.lstat()
        parent = key.parent.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size < MIN_KEY_BYTES
                or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or stat.S_IMODE(parent.st_mode) != 0o700):
            raise ValueError
    except (ValueError, OSError, RuntimeError):
        raise ValueError("vm_writer_key_invalid") from None
    try:
        allowed_models = _read_allowed_models(cfg, st)
        resolved_cfg_model = (
            _resolve_config_model_in_allowlist(cfg.model, allowed_models)
            if allowed_models is not None
            else None
        )
        if resolved_cfg_model is None:
            raise ValueError
    except (ValueError, OSError, RecursionError):
        raise ValueError(VM_WRITER_MODEL_NOT_ALLOWED) from None
    if (
        require_expected
        or expected_model is not None
        or expected_family is not None
        or launch_model is not None
        or expected_launch_group is not None
    ):
        if require_expected and (type(expected_family) is not str or not expected_family.strip()):
            raise ValueError(VM_WRITER_IDENTITY_MISSING)
        resolved_launch, err = resolve_vm_writer_model(
            cfg,
            expected_model,
            expected_family,
            allowed_models=allowed_models,
            launch_model=launch_model,
            expected_launch_group=expected_launch_group,
        )
        if err is not None or resolved_launch is None:
            raise ValueError(err or VM_WRITER_MODEL_NOT_ALLOWED)
        return cfg._replace(model=resolved_launch)
    return cfg._replace(model=resolved_cfg_model)



def _heredoc_delim(index: int, cmd: str) -> str:
    delim = f"__WORKRO_CMD_{index}__"
    while delim in cmd:
        delim += "_X"
    return delim


def build_vm_writer_suite_cmd(verify_commands: Sequence[str]) -> str:
    """Build one POSIX shell script running ``verify_commands`` in order, fail-fast.

    Each command stands on its own line so a trailing ``#`` shell comment cannot
    swallow later syntax, and the real non-zero exit code of the first failing
    command is preserved.
    """
    if isinstance(verify_commands, (str, bytes, bytearray)) or not isinstance(
        verify_commands, Sequence
    ):
        raise ValueError("verify_commands must be a non-empty sequence of strings")
    if len(verify_commands) == 0:
        raise ValueError("verify_commands must not be empty")

    validated: List[str] = []
    for index, cmd in enumerate(verify_commands):
        if not isinstance(cmd, str):
            raise ValueError(f"verify_commands[{index}] must be a str")
        if "\x00" in cmd:
            raise ValueError(f"verify_commands[{index}] must not contain NUL")
        if "\n" in cmd or "\r" in cmd:
            raise ValueError(f"verify_commands[{index}] must not contain a newline")
        if not cmd.strip():
            raise ValueError(f"verify_commands[{index}] must not be blank")
        validated.append(cmd)

    lines: List[str] = []
    for index, cmd in enumerate(validated):
        delim = _heredoc_delim(index, cmd)
        lines.append("__workro_cmd=''")
        lines.append(f"IFS= read -r __workro_cmd <<'{delim}'")
        lines.append(cmd)
        lines.append(delim)
        lines.append(_FAIL_FAST_GUARD)
        lines.append('/bin/sh -c -- "$__workro_cmd"')
        lines.append(_FAIL_FAST_GUARD)
    return "\n".join(lines) + "\n"


def _coerce_path_str(value: object) -> Optional[str]:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, os.PathLike):
        fspath = os.fspath(value)
        if not isinstance(fspath, str):
            return None
        raw = fspath
    else:
        return None
    if not raw or not raw.strip() or "\x00" in raw:
        return None
    return raw


def _path_segments(raw: str) -> List[str]:
    if os.altsep:
        raw = raw.replace(os.altsep, os.sep)
    return raw.split(os.sep)


def _has_parent_traversal(raw: str) -> bool:
    return ".." in _path_segments(raw)


def _has_disallowed_symlink(raw_dir: str) -> bool:
    """Return True if any component of ``raw_dir`` is a non-system symlink."""
    if os.path.isabs(raw_dir):
        cur = os.sep
    else:
        cwd = os.getcwd()
        if _has_disallowed_symlink(cwd):
            return True
        cur = cwd
    for seg in _path_segments(raw_dir):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return True
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            if cur not in _SYS_SYMLINKS or os.path.realpath(cur) != f"/private{cur}":
                return True
    return False


def _valid_pinned_base(pinned_base: object) -> bool:
    if not isinstance(pinned_base, str):
        return False
    if not pinned_base or pinned_base != pinned_base.strip():
        return False
    if pinned_base.startswith("-"):
        return False
    return not any(
        ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in pinned_base
    )


def _valid_timeout_s(timeout_s: object) -> bool:
    if type(timeout_s) not in (int, float):
        return False
    try:
        value = float(timeout_s)
    except OverflowError:
        return False
    return math.isfinite(value) and 0.0 < value <= MAX_TARBALL_TIMEOUT_S


class _TreeEntry(NamedTuple):
    mode: str
    obj_type: str
    oid: str
    path: str
    tar_type: bytes
    perm: int


def _is_hex_oid(value: str, expected_len: Optional[int] = None) -> bool:
    if expected_len is not None:
        if len(value) != expected_len:
            return False
    elif len(value) not in (40, 64):
        return False
    return all(ch in _HEX_CHARS for ch in value)


def _remaining_timeout(deadline: float) -> Optional[float]:
    rem = deadline - time.monotonic()
    return rem if rem > 0.0 else None


def _git_base_argv(repo_real: str) -> List[str]:
    return [
        "git",
        "--no-replace-objects",
        "--no-pager",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "-c",
        "protocol.allow=never",
        "-C",
        repo_real,
    ]


def _resolve_commit(
    repo_real: str, pinned_base: str, git_env: Dict[str, str], deadline: float
) -> Optional[str]:
    """Resolve ``pinned_base`` to a full commit id, or ``None`` if it is not a commit."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return None
    argv = [
        *_git_base_argv(repo_real),
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{pinned_base}^{{commit}}",
    ]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=rem,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    try:
        commit_id = proc.stdout.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not _is_hex_oid(commit_id):
        return None
    return commit_id


def _read_commit_meta(
    repo_real: str, commit_id: str, git_env: Dict[str, str], deadline: float
) -> Optional[Tuple[str, int]]:
    """Read ``(tree_id, committer_timestamp)`` directly from the raw commit object."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return None
    argv = [*_git_base_argv(repo_real), "cat-file", "commit", commit_id]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=rem,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None

    header_block = proc.stdout.split(b"\n\n", 1)[0]
    tree_id: Optional[str] = None
    commit_mtime: Optional[int] = None
    oid_len = len(commit_id)
    for line in header_block.split(b"\n"):
        if not line or line.startswith(b" "):
            continue
        if line.startswith(b"tree "):
            if tree_id is not None:
                return None
            try:
                candidate = line[5:].decode("ascii")
            except UnicodeDecodeError:
                return None
            if not _is_hex_oid(candidate, oid_len):
                return None
            tree_id = candidate
        elif line.startswith(b"committer "):
            if commit_mtime is not None:
                return None
            parts = line.rsplit(b" ", 2)
            if len(parts) != 3 or not parts[2]:
                return None
            try:
                commit_mtime = int(parts[1].decode("ascii"))
                parts[2].decode("ascii")
            except (UnicodeDecodeError, ValueError):
                return None
    if tree_id is None or commit_mtime is None:
        return None
    return tree_id, commit_mtime


def _list_tree_entries(
    repo_real: str,
    tree_id: str,
    oid_len: int,
    git_env: Dict[str, str],
    deadline: float,
) -> Optional[List[_TreeEntry]]:
    """List exact committed tree entries using ``git ls-tree -r -t -z``."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return None
    argv = [*_git_base_argv(repo_real), "ls-tree", "-r", "-t", "-z", tree_id]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=rem,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    if not proc.stdout:
        return []
    if not proc.stdout.endswith(b"\x00"):
        return None

    entries: List[_TreeEntry] = []
    seen_paths = set()
    for rec in proc.stdout[:-1].split(b"\x00"):
        if b"\t" not in rec:
            return None
        meta_bytes, raw_path = rec.split(b"\t", 1)
        meta_parts = meta_bytes.split(b" ")
        if len(meta_parts) != 3:
            return None
        try:
            mode = meta_parts[0].decode("ascii")
            obj_type = meta_parts[1].decode("ascii")
            oid = meta_parts[2].decode("ascii")
        except UnicodeDecodeError:
            return None
        spec = _TREE_MODES.get(mode)
        if spec is None or spec[0] != obj_type:
            return None
        if not _is_hex_oid(oid, oid_len):
            return None
        if (
            not raw_path
            or b"\x00" in raw_path
            or raw_path.startswith(b"/")
            or raw_path.endswith(b"/")
        ):
            return None
        if any(seg in (b"", b".", b"..") for seg in raw_path.split(b"/")):
            return None
        path = raw_path.decode("utf-8", "surrogateescape")
        if path in seen_paths:
            return None
        seen_paths.add(path)
        entries.append(
            _TreeEntry(
                mode=mode,
                obj_type=obj_type,
                oid=oid,
                path=path,
                tar_type=spec[1],
                perm=spec[2],
            )
        )
    return entries


def _read_exact(stream: io.BufferedReader, length: int) -> Optional[bytes]:
    if length == 0:
        return b""
    chunks: List[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


class _ExactStreamReader:
    """Bounded reader yielding exactly ``length`` bytes from ``stream``."""

    def __init__(self, stream: io.BufferedReader, length: int) -> None:
        self._stream = stream
        self.remaining = length

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        want = self.remaining if size < 0 or size > self.remaining else size
        data = _read_exact(self._stream, want)
        if data is None:
            return b""
        self.remaining -= len(data)
        return data


def _reap_tarball_proc(
    proc: subprocess.Popen,
    *,
    wait_timeout_s: float = _TARBALL_REAP_WAIT_S,
) -> None:
    """Terminate and reap a tarball subprocess (and its POSIX process group) with bounded wait."""
    if os.name == "posix":
        try:
            sys_io.reap_process_group(proc, term_grace_s=0.1, kill_grace_s=0.2)
        except (OSError, TypeError, ValueError):
            try:
                proc.kill()
            except OSError:
                pass
    elif proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=wait_timeout_s)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _write_tarball_from_tree(
    repo_real: str,
    entries: List[_TreeEntry],
    commit_mtime: int,
    tmp_path: str,
    git_env: Dict[str, str],
    deadline: float,
) -> bool:
    """Stream raw git blobs via ``git cat-file --batch`` into a PAX gzip tarball."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return False
    gzip_mtime = commit_mtime if 0 <= commit_mtime <= 0xFFFFFFFF else 0
    blob_entries = [entry for entry in entries if entry.obj_type == "blob"]

    proc: Optional[subprocess.Popen] = None
    timer: Optional[threading.Timer] = None
    timed_out = threading.Event()
    reap_lock = threading.Lock()
    succeeded = False
    try:
        with tempfile.TemporaryFile(dir=os.path.dirname(tmp_path)) as oid_fh:
            if blob_entries:
                for entry in blob_entries:
                    oid_fh.write(f"{entry.oid}\n".encode("ascii"))
                oid_fh.flush()
                oid_fh.seek(0)
                popen_kw: Dict[str, Any] = {
                    "stdin": oid_fh,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.DEVNULL,
                    "env": git_env,
                    "shell": False,
                }
                if os.name == "posix":
                    popen_kw["start_new_session"] = True
                proc = subprocess.Popen(
                    [*_git_base_argv(repo_real), "cat-file", "--batch"],
                    **popen_kw,
                )

                def _kill_on_timeout() -> None:
                    timed_out.set()
                    assert proc is not None
                    with reap_lock:
                        _reap_tarball_proc(proc)

                timer = threading.Timer(rem, _kill_on_timeout)
                timer.daemon = True
                timer.start()

            with open(tmp_path, "wb") as raw_fh:
                with gzip.GzipFile(
                    filename="",
                    mode="wb",
                    fileobj=raw_fh,
                    mtime=gzip_mtime,
                ) as gz_fh:
                    with tarfile.open(
                        fileobj=gz_fh,
                        mode="w",
                        format=tarfile.PAX_FORMAT,
                        encoding="utf-8",
                        errors="surrogateescape",
                    ) as tf:
                        for entry in entries:
                            if timed_out.is_set() or _remaining_timeout(deadline) is None:
                                return False
                            ti = tarfile.TarInfo(name=entry.path)
                            ti.type = entry.tar_type
                            ti.mode = entry.perm
                            ti.mtime = commit_mtime
                            ti.uid = 0
                            ti.gid = 0
                            ti.uname = "root"
                            ti.gname = "root"
                            if entry.obj_type != "blob":
                                ti.size = 0
                                tf.addfile(ti)
                                continue

                            assert proc is not None and proc.stdout is not None
                            hdr_line = proc.stdout.readline(256)
                            if not hdr_line.endswith(b"\n"):
                                return False
                            hdr_parts = hdr_line[:-1].split(b" ")
                            if len(hdr_parts) != 3:
                                return False
                            try:
                                got_oid = hdr_parts[0].decode("ascii")
                                got_type = hdr_parts[1]
                                size = int(hdr_parts[2].decode("ascii"))
                            except (UnicodeDecodeError, ValueError):
                                return False
                            if got_oid != entry.oid or got_type != b"blob" or size < 0:
                                return False

                            if entry.tar_type == tarfile.SYMTYPE:
                                if size > _MAX_SYMLINK_TARGET_BYTES:
                                    return False
                                target_bytes = _read_exact(proc.stdout, size)
                                if target_bytes is None or b"\x00" in target_bytes:
                                    return False
                                if _read_exact(proc.stdout, 1) != b"\n":
                                    return False
                                ti.size = 0
                                ti.linkname = target_bytes.decode(
                                    "utf-8", "surrogateescape"
                                )
                                tf.addfile(ti)
                            else:
                                ti.size = size
                                reader = _ExactStreamReader(proc.stdout, size)
                                tf.addfile(ti, reader)
                                if reader.remaining != 0:
                                    return False
                                if _read_exact(proc.stdout, 1) != b"\n":
                                    return False

        if proc is not None:
            assert proc.stdout is not None
            if proc.stdout.read(1) != b"":
                return False
            proc.stdout.close()
            wait_rem = _remaining_timeout(deadline)
            if wait_rem is None:
                return False
            if proc.wait(timeout=wait_rem) != 0 or timed_out.is_set():
                return False
        succeeded = True
        return True
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError, ValueError):
        return False
    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if not succeeded or proc.poll() is None:
                with reap_lock:
                    _reap_tarball_proc(proc)


def build_vm_writer_tarball(
    base_repo: PathLikeStr,
    pinned_base: str,
    dest_tarball: PathLikeStr,
    *,
    timeout_s: float = DEFAULT_TARBALL_TIMEOUT_S,
) -> bool:
    """Archive ``pinned_base`` from ``base_repo`` into a gzip tarball at ``dest_tarball``.

    The pin is first resolved with ``git rev-parse --verify`` to a full commit
    id (trees, blobs and tags of non-commits are rejected), then the exact
    committed tree entries and raw blob bytes are read via git plumbing
    (``cat-file`` / ``ls-tree`` with ``--no-replace-objects``) and written to a
    PAX gzip tarball in Python. Repository-local ``tar.*.command`` config and
    attributes (``export-ignore``, ``export-subst``) are never executed or
    applied. Uses ``git`` with an argv list, ``shell=False``, and a bounded
    timeout. Returns ``False`` without raising when inputs are invalid, the
    commit is absent, or ``git`` fails, and never leaves a partial destination
    file on failure.
    """
    if not _valid_timeout_s(timeout_s) or not _valid_pinned_base(pinned_base):
        return False

    repo_raw = _coerce_path_str(base_repo)
    dest_raw = _coerce_path_str(dest_tarball)
    if repo_raw is None or dest_raw is None:
        return False
    if dest_raw.endswith(os.sep) or (os.altsep and dest_raw.endswith(os.altsep)):
        return False
    if _has_parent_traversal(dest_raw):
        return False

    try:
        repo_st = os.stat(repo_raw)
        if not stat.S_ISDIR(repo_st.st_mode):
            return False
        repo_real = os.path.realpath(repo_raw)
        if not os.path.samestat(repo_st, os.stat(repo_real)):
            return False

        dest_parent_raw, dest_name = os.path.split(dest_raw)
        if not dest_name or dest_name in (".", ".."):
            return False
        dest_parent_raw = dest_parent_raw or "."
        if _has_disallowed_symlink(dest_parent_raw):
            return False
        parent_st = os.stat(dest_parent_raw)
        if not stat.S_ISDIR(parent_st.st_mode):
            return False
        dest_parent = os.path.realpath(dest_parent_raw)
        if not os.path.samestat(parent_st, os.stat(dest_parent)):
            return False
        dest_path = os.path.join(dest_parent, dest_name)
        try:
            dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None and not stat.S_ISREG(dest_st.st_mode):
            return False
    except OSError:
        return False

    raw_path = os.environ.get("PATH") or os.defpath
    git_env: Dict[str, str] = {
        "PATH": raw_path if "\x00" not in raw_path else os.defpath,
        **_GIT_ISOLATION_ENV,
    }
    repo_parent = os.path.dirname(repo_real)
    if repo_parent and repo_parent != repo_real:
        git_env["GIT_CEILING_DIRECTORIES"] = repo_parent

    deadline = time.monotonic() + float(timeout_s)
    commit_id = _resolve_commit(repo_real, pinned_base, git_env, deadline)
    if commit_id is None:
        return False
    commit_meta = _read_commit_meta(repo_real, commit_id, git_env, deadline)
    if commit_meta is None:
        return False
    tree_id, commit_mtime = commit_meta
    entries = _list_tree_entries(
        repo_real, tree_id, len(commit_id), git_env, deadline
    )
    if entries is None:
        return False

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".workro-tar-",
            suffix=".tmp",
            dir=dest_parent,
        )
        os.close(fd)
        if not _write_tarball_from_tree(
            repo_real,
            entries,
            commit_mtime,
            tmp_path,
            git_env,
            deadline,
        ):
            return False
        if not os.path.isfile(tmp_path):
            return False
        with open(tmp_path, "rb") as fh:
            if fh.read(2) != _GZIP_MAGIC:
                return False
        if _has_disallowed_symlink(dest_parent_raw):
            return False
        if not os.path.samestat(parent_st, os.stat(dest_parent)):
            return False
        try:
            final_dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            final_dest_st = None
        if final_dest_st is not None and not stat.S_ISREG(final_dest_st.st_mode):
            return False
        os.replace(tmp_path, dest_path)
        tmp_path = None
        return True
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
