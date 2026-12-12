"""Exact-key record validators and push-credential parsing."""
from __future__ import annotations

import unicodedata

from .accept_core import *
from .accept_paths import *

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

def normalize_family(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[cleaned]
    return cleaned if cleaned in VALID_FAMILIES else None

def _is_clean_str(val: Any) -> bool:
    """Return True iff val is a non-empty string with no leading/trailing whitespace or control chars."""
    return isinstance(val, str) and bool(val) and val == val.strip() and not _has_control_chars(val)

def _is_verdict_text(val: Any) -> bool:
    """Allow tab and newline findings; other Cc/Cf controls stay forbidden."""
    if not isinstance(val, str) or not val or val != val.strip():
        return False
    return all(ch in "\t\n\r" or unicodedata.category(ch) not in ("Cc", "Cf") for ch in val)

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
    if not _is_verdict_text(verdict_val):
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

__all__ = [name for name in globals() if not name.startswith("__")]
