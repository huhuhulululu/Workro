"""Workro trusted evidence store under the ledger state directory."""
from __future__ import annotations

from .accept_core import *
from .accept_policy import *
from .accept_fs import *

def _store_file_path(ledger: Ledger, subdir: str, node: str) -> Path:
    node_key = hashlib.sha256(node.encode("utf-8")).hexdigest()
    return Path(ledger.state_dir) / "evidence" / subdir / f"{node_key}.json"

def _write_store_json_atomic(path: Path, payload_bytes: bytes) -> Optional[str]:
    """Atomically write regular JSON file inside Workro's state dir (folders 0700); refuse symlinks."""
    try:
        evidence_root = path.parent.parent
        for d in (evidence_root, path.parent):
            created = not os.path.lexists(d)
            if created:
                os.makedirs(d, mode=0o700, exist_ok=True)
            st = os.lstat(d)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                return f"store directory is invalid or symlink: {d.name}"
            if created or st.st_mode & 0o077:
                os.chmod(d, 0o700)  # The umask can also take rights from a new folder.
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
            return _cap_fail(
                "audit_entry_failed",
                _redact_error_text(err or (res.stderr.strip() if res else "local audit entry failed")),
            )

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
        outputs = _review_diff_outputs(repo_path, norm_base, norm_tip, runner)
        if outputs is None:
            return _cap_fail("diff_compute_failed", "failed to compute review diff for audit capture")
        listing, patch = outputs
        if hashlib.sha256(listing.encode("utf-8")).hexdigest() != norm_diff:
            return _cap_fail("audit_binding_mismatch", "computed diff_sha256 does not match requested diff_sha256")
        raw_doc = {
            "session": clean_session,
            "node": clean_node,
            "repo": norm_repo,
            "base": norm_base,
            "tip": norm_tip,
            "diff_sha256": norm_diff,
            "commands": [
                {"command": shlex.join(["git", *diff_digest_args(norm_base, norm_tip)]), "exit_code": 0, "stdout": listing},
                {"command": f"git diff {norm_base}..{norm_tip}", "exit_code": 0, "stdout": patch},
            ],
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

__all__ = [name for name in globals() if not name.startswith("__")]
