from __future__ import annotations
from workro.exec_local_config import *
from workro.accept import _is_path_within_dir as _is_within_dir
from workro.host_reservations import (
    HostReservationError,
    count_local_attempts,
    counts as reservation_counts,
    heartbeat as reservation_heartbeat,
    lock_path as reservation_lock_path,
    reap_expired_reservations,
    registry_path as reservation_registry_path,
    release as release_reservation,
    replay_activity,
    reserve as reserve_slot,
)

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
    pass_fds: Tuple[int, ...] = (),
) -> CommandResult:
    """Default subprocess runner used when no fake runner is injected."""
    fsize = _FETCH_RLIMIT_FSIZE.get()
    preexec = _make_fsize_preexec(fsize) if (fsize is not None and resource is not None and hasattr(resource, "RLIMIT_FSIZE")) else None
    proc = subprocess.run(
        list(argv), cwd=cwd, env=dict(env) if env is not None else None, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, preexec_fn=preexec,
        check=False, pass_fds=pass_fds,
    )
    return CommandResult(proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace"))


def _normalize_command_result(raw: Any) -> CommandResult:
    if isinstance(raw, CommandResult):
        rc, out, err = raw.returncode, raw.stdout, raw.stderr
    elif isinstance(raw, tuple) and len(raw) in (2, 3):
        rc, out, err = (*raw, "")[:3]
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


def _count_local_submitted_unsettled(ledger: Ledger) -> Optional[int]:
    try:
        return count_local_attempts(ledger.read_events())
    except (LedgerError, OSError, HostReservationError):
        return None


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
    limits = readings.load_limits(Path(limits_path) if limits_path is not None else None)
    worker_cap: Optional[int] = None
    proc_cap: Optional[int] = None

    def _sat(ok: bool, reason: Optional[str], state: str, aw: Optional[int], ep: Optional[int]) -> Dict[str, Any]:
        return {"ok": ok, "saturated": not ok, "reason": reason, "active_workers": aw, "external_procs": ep,
                "state": state, "max_active_workers": worker_cap, "max_external_procs": proc_cap}

    if not limits.get("valid"):
        return _sat(False, limits["reason"], "unknown", None, None)
    worker_cap, proc_cap = int(limits["max_active_workers"]), int(limits["max_external_procs"])
    soft_workers = limits.get("local_workers_soft")

    def _readings_run_cmd(argv: Sequence[str], timeout: Optional[float] = None, env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
        res = _invoke_runner(runner, argv, cwd=None, env=env, timeout=timeout)
        return res.returncode, res.stdout

    try:
        map_path = Path(readings_map_path) if readings_map_path is not None else None
        cfg_dir = map_path.expanduser().parent if map_path is not None else resolve_config_dir()
        snap = readings.snapshot(
            now=now, parsed_limits=limits, capacity_script=capacity_script, orca_cmd=orca_cmd, run_cmd=_readings_run_cmd,
            readings_map_path=map_path, include_accounts=False, config_dir=cfg_dir,
        )
    except Exception:
        return _sat(False, "local_saturation_unknown", "unknown", None, None)
    if isinstance(snap, Mapping) and "reason" in snap:
        return _sat(False, snap["reason"], "unknown", None, None)
    local = snap.get("local") if isinstance(snap, Mapping) else None
    if not isinstance(local, Mapping):
        return _sat(False, "local_saturation_unknown", "unknown", None, None)
    active_workers, external_procs, state = local.get("active_workers"), local.get("external_procs"), local.get("state")
    aw = active_workers if _is_strict_int(active_workers) else None
    ep = external_procs if _is_strict_int(external_procs) else None
    if aw is None or aw < 0 or ep is None or ep < 0 or state not in ("enough", "exhausted", "unknown"):
        return _sat(False, "local_saturation_unknown", "unknown", aw, ep)
    if aw >= worker_cap:
        return _sat(False, "active_workers_saturated", "exhausted", aw, ep)
    if ep >= proc_cap:
        return _sat(False, "external_procs_saturated", "exhausted", aw, ep)
    if ledger is not None and isinstance(soft_workers, int):
        unsettled = _count_local_submitted_unsettled(ledger)
        if unsettled is None:
            return _sat(False, "ledger_unreadable", "unknown", aw, ep)
        if unsettled >= soft_workers:
            return _sat(False, "ledger_submitted_saturated", "exhausted", aw, ep)
    if state != "enough":
        return _sat(False, "local_saturated" if state == "exhausted" else "local_saturation_unknown", state, aw, ep)
    return _sat(True, None, "enough", aw, ep)


# ---------- Path & Worktree Isolation ----------


def _safe_segment(token: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", token)


def _require_under_state(path: str, state_dir: str, what: str) -> str:
    if not _is_within_dir(path, state_dir):
        raise ExecLocalError(f"{what} escapes WORKRO_STATE_DIR", code="path_escapes_state_dir")
    return path


_WT_HANDLE_RE = re.compile(r"^wt_[0-9a-f]{16}$")

def _worktree_handle_for(worktree_path: str) -> str:
    return "wt_" + hashlib.sha256(os.path.realpath(worktree_path).encode("utf-8")).hexdigest()[:16]

def _register_worktree_handle(state_dir: str, worktree_path: str) -> str:
    handle = _worktree_handle_for(worktree_path)
    dest = _require_under_state(os.path.join(state_dir, "worktree-handles", f"{handle}.json"), state_dir, "computed handle path")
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
    return _require_under_state(
        os.path.join(state_dir, "verdicts", _safe_segment(task_id), _safe_segment(node_id), f"attempt-{attempt_id}.verdict.json"),
        state_dir,
        "computed verdict path",
    )


def _attempt_subpath(state_dir: str, category: str, dispatch: DispatchRecord, leaf: Optional[str] = None) -> str:
    base = os.path.join(
        state_dir,
        category,
        _safe_segment(dispatch.task_id),
        _safe_segment(dispatch.node_id),
    )
    return _require_under_state(
        os.path.join(base, leaf if leaf is not None else f"attempt-{dispatch.attempt_id}"),
        state_dir,
        "computed state path",
    )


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


def _write_spec_file(state_dir: str, dispatch: DispatchRecord, *, readonly_review: bool = False, hop: Optional[int] = None) -> str:
    spec_path = _attempt_subpath(state_dir, "specs", dispatch, _spec_leaf(dispatch, hop=hop))
    if os.path.lexists(spec_path):
        raise ExecLocalError("spec file already exists for this attempt and lane", code="spec_file_already_exists")
    os.makedirs(os.path.dirname(spec_path), exist_ok=True)
    content = dispatch.spec_text
    if readonly_review:
        lines = [dispatch.spec_text, "", "---", "mode: read-only", f"base_sha: {dispatch.base_sha}"]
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


def scratch_path(state_dir: str, task_id: str, node_id: str, attempt_id: int, lane: str) -> str:
    """Name the only folder for temporary files of one local attempt. Sockets need the short name."""
    key = json.dumps([task_id, node_id, attempt_id, lane])
    return os.path.join(state_dir, "tmp", hashlib.sha256(key.encode("utf-8")).hexdigest()[:10])


_MAX_OWNED_LIST_BYTES = 16 * 1024 * 1024


def _owned_list_path(state_dir: str, rec: Union[DispatchRecord, ExecutionResult]) -> str:
    """Path of one attempt's owned-file list, rebuilt from state dir, task id, node id, attempt, and lane."""
    leaf = _spec_leaf(rec)[: -len(".spec.txt")] + ".owned.json"  # type: ignore[arg-type]
    return _attempt_subpath(state_dir, "owned-files", rec, leaf)  # type: ignore[arg-type]


def _write_owned_list(state_dir: str, dispatch: DispatchRecord) -> str:
    dest = _owned_list_path(state_dir, dispatch)
    _atomic_write_bytes(dest, (json.dumps(list(dispatch.owned_files), ensure_ascii=True) + "\n").encode("ascii"))
    return dest


def _read_owned_list(state_dir: str, execution: ExecutionResult) -> Optional[List[str]]:
    """Return the owned-file patterns recorded at dispatch, or None when missing or unreadable."""
    state_real = os.path.realpath(state_dir)
    try:
        path = _owned_list_path(state_real, execution)
        data, err = _read_regular_bytes_nofollow(Path(path), max_bytes=_MAX_OWNED_LIST_BYTES, anchor_dir=Path(state_real))
        doc = json.loads(data.decode("utf-8")) if err is None and data is not None else None
    except (ExecLocalError, OSError, ValueError):
        return None
    return doc if isinstance(doc, list) and doc and all(isinstance(p, str) for p in doc) else None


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
    src_path: Any, *, state_dir: str, node_id: str, attempt_id: int, task_id: Optional[str] = None,
    worktree_path: Optional[str] = None, allow_verdict_location: bool = False,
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
    in_worktree, wt_real, wt_syms = False, None, set()
    if (_is_canonical_str(worktree_path) and os.path.isabs(worktree_path) and not os.path.islink(worktree_path) and os.path.isdir(worktree_path)):
        wt_real = os.path.realpath(worktree_path)
        wt_syms = _symlink_ancestors(worktree_path) or set()
        allowed_base_syms.update(wt_syms)
        in_worktree = src_real.startswith(wt_real + os.sep)
    state_real = os.path.realpath(state_dir)
    state_syms = _symlink_ancestors(state_dir) or set()
    in_verdict = False
    if allow_verdict_location and _is_canonical_str(task_id):
        assert task_id is not None
        allowed_base_syms.update(state_syms)
        in_verdict = src_real == os.path.join(state_real, "verdicts", _safe_segment(task_id), _safe_segment(node_id), f"attempt-{attempt_id}.verdict.json")

    def _symlink_parent() -> None:
        raise ExecLocalError("report_path traverses a symlinked parent", code="report_artifact_symlink")

    def _under(parent: str, root: Optional[str]) -> bool:
        return root is not None and (parent == root or parent.startswith(root + os.sep))

    if in_worktree or in_verdict:
        if not src_syms.issubset(wt_syms if in_worktree else state_syms):
            _symlink_parent()
        root_real = wt_real if in_worktree else state_real
        raw_base = worktree_path if in_worktree else os.path.normpath(state_dir)
        assert root_real is not None and raw_base is not None
        prefix = raw_base if src_path.startswith(raw_base + "/") else root_real if src_path.startswith(root_real + "/") else ""
        rel_str = src_path[len(prefix) + 1 :] if prefix else ""
        if not rel_str:
            _symlink_parent()
    else:
        for sym in src_syms - allowed_base_syms:
            if _under(os.path.realpath(os.path.dirname(sym)), wt_real) or _under(os.path.realpath(os.path.dirname(sym)), state_real):
                _symlink_parent()
        raise ExecLocalError("report_path must reside inside recorded worktree or assigned review verdict location", code="invalid_report_path")
    data, read_err = _read_regular_bytes_nofollow(
        Path(root_real) / rel_str, max_bytes=MAX_REPORT_ARTIFACT_BYTES, anchor_dir=Path(root_real),
        reject_dir_symlinks=True, require_single_link=True,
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
    _atomic_write_bytes(_require_under_state(os.path.join(state_dir, rel_path), state_dir, "computed report artifact path"), data)
    return rel_path


def _adapt_accept_runner(runner: Optional[RunnerFn], *, default_timeout: Optional[float] = None) -> Optional[Callable[..., AcceptCommandResult]]:
    if runner is None:
        return None

    def _wrapped(argv: Sequence[str], *, cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None, timeout: Optional[float] = None) -> AcceptCommandResult:
        r = _invoke_runner(runner, argv, cwd=cwd, env=env, timeout=timeout if timeout is not None else default_timeout)
        return AcceptCommandResult(r.returncode, r.stdout, r.stderr)

    return _wrapped


def _verify_base_commit_in_repo(
    target_repo_path: str, base_sha: str, runner: RunnerFn, *, git_cmd: str = "git", state_dir: Optional[str] = None,
    expected_rules_digest: Optional[str] = None, verify_rules: bool = False,
) -> Optional[str]:
    if not os.path.isdir(target_repo_path):
        raise ExecLocalError("target repo directory does not exist", code="target_repo_missing")
    from workro import accept as _accept
    roots: List[str] = []
    verified_rules_digest: Optional[str] = None
    try:
        clean_dir, clean_home, f_err, _ = _accept._ensure_and_fetch_clean_repo(
            Path(target_repo_path), state_dir=state_dir, runner=_adapt_accept_runner(runner, default_timeout=15.0),
            snapshot_roots=roots, git_cmd=git_cmd, include_source_head=_accept._source_head_is_resolvable(Path(target_repo_path)),
        )
        if f_err is not None or clean_dir is None:
            raise ExecLocalError("failed to verify base_sha in target repo", code="base_commit_unverified")
        git_env = _clean_git_env(clean_home)
        res = _invoke_runner(runner, [git_cmd, "-C", str(clean_dir), "rev-parse", "--verify", f"{base_sha}^{{commit}}"], env=git_env, timeout=15.0)
        if res.returncode != 0 or res.stdout.strip() != base_sha:
            raise ExecLocalError(f"base_sha {base_sha} not found in target repo", code="base_commit_not_found")
        if verify_rules:
            verified_rules_digest, rules_err = rule_bundle.verify_git_commit_rules(
                clean_dir, base_sha, expected_rules_digest, runner=runner, git_cmd=git_cmd, env=git_env, timeout=15.0,
            )
            if rules_err is not None or verified_rules_digest is None:
                raise ExecLocalError("committed AGENTS.md verification failed for base_sha", code=rules_err or rule_bundle.RULES_UNREADABLE_REASON)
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
    flagged = (
        obj.get("effects") or obj.get("residualResources") or obj.get("effectsApplied") is True
        or obj.get("submitted") is True or obj.get("reached_submit_point") is True
    )
    return bool(flagged) or any(isinstance(obj.get(key), str) and obj.get(key).strip() for key in ("dispatchId", "dispatch_id"))


def _extract_error_code(
    output: str, stderr: str = "", *, known_codes: FrozenSet[str] = frozenset(),
) -> Tuple[Optional[str], bool]:
    """Return (error_code, has_post_submit_effects) from JSON or plain-text refusal output."""
    mentions_dispatch = "dispatchId=" in (output or "") or "dispatchId=" in (stderr or "")
    doc = _try_parse_json_obj(output)
    if doc is None and stderr:
        doc = _try_parse_json_obj(stderr)
    if doc is not None:
        result, err = doc.get("result"), doc.get("error")
        sections = (
            doc, result, err, err.get("data") if isinstance(err, Mapping) else None,
            result.get("dispatch") if isinstance(result, Mapping) else None,
        )
        effects = mentions_dispatch or any(_mapping_has_post_submit_effects(section) for section in sections)
        code = doc.get("code") or doc.get("error_code") or doc.get("reject_code")
        if code is None and isinstance(err, Mapping):
            code = err.get("code") or err.get("reject_code")
        return (code if _is_canonical_str(code) else None), effects
    combined = "\n".join(part for part in (stderr or "", output or "") if part)
    if not combined:
        return None, mentions_dispatch
    kv_match = re.search(r"(?<![A-Za-z0-9_])(?:error_code|reject_code|code)\s*[:=]\s*([A-Za-z0-9_.-]+)", combined)
    cand = kv_match.group(1) if kv_match else None
    if _is_canonical_str(cand):
        return cand, mentions_dispatch
    for known in sorted(known_codes):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(known)}(?![A-Za-z0-9_])", combined):
            return known, mentions_dispatch
    return None, mentions_dispatch


def _is_declared_pre_submit_refusal(
    res: CommandResult, lane_cfg: LaneConfig, *, has_artifact_or_dispatch: bool, extra_reject_codes: FrozenSet[str] = frozenset(),
) -> bool:
    """Return True only when command output proves rejection prior to submit_point."""
    if res.returncode == 0 or has_artifact_or_dispatch or not (lane_cfg.reject_codes or extra_reject_codes):
        return False
    str_codes = frozenset(code for code in lane_cfg.reject_codes if isinstance(code, str)) | extra_reject_codes
    err_code, has_effects = _extract_error_code(res.stdout, res.stderr, known_codes=str_codes)
    if has_effects:
        return False
    if err_code is not None and err_code in extra_reject_codes:
        return True
    return any(
        (_is_strict_int(declared) and res.returncode == declared) or (isinstance(declared, str) and err_code == declared)
        for declared in lane_cfg.reject_codes
    )


def _validate_non_repo_completion(output: str) -> Tuple[bool, Optional[str]]:
    """Validate structured completion reply from local_non_repo entry."""
    doc = _try_parse_json_obj(output)
    if doc is None or doc.get("ok") is not True:
        return False, None
    res = doc.get("result") if isinstance(doc.get("result"), Mapping) else {}
    disp = res.get("dispatch") if isinstance(res, Mapping) and isinstance(res.get("dispatch"), Mapping) else {}
    candidates = (
        doc.get("dispatchId"), doc.get("dispatch_id"), res.get("dispatchId"), res.get("dispatch_id"),
        disp.get("id"), disp.get("dispatchId"), disp.get("dispatch_id"),
    )
    for cand in candidates:
        if cand is not None:
            return (True, cand) if _is_valid_dispatch_id(cand) else (False, None)
    statuses = (doc.get("status"), res.get("status") if isinstance(doc.get("result"), Mapping) else None)
    return (True, None) if any(status in ("ok", "completed") for status in statuses) else (False, None)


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

_LEDGER_COPY_FIELDS = (
    "lane", "node_id", "task_id", "attempt_id", "base_sha", "target_repo_key", "node_type", "agent", "model",
    "launch_model", "effort", "account_handle", "family", "fence", "branch", "rules_digest",
)
_READING_STATES = ("enough", "exhausted", "unknown")


def _base_ledger_event(event_type: str, dispatch: DispatchRecord, ts: float, *, include_fence: bool) -> Dict[str, Any]:
    ev: Dict[str, Any] = {
        "type": event_type, "node": dispatch.node_id, "graph": dispatch.task_id, "feature": dispatch.task_id,
        "node_type": dispatch.node_type, "placement": dispatch.lane, "agent": dispatch.agent, "model": dispatch.model,
        "effort": dispatch.effort, "account": dispatch.account_handle, "family": dispatch.family,
        "attempt": dispatch.attempt_id, "timestamp": ts,
        "dispatched_at": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    for key, val in (
        ("launch_model", dispatch.launch_model), ("branch", dispatch.branch), ("repo", dispatch.target_repo_key),
        ("sha", dispatch.base_sha), ("commit", dispatch.tip_sha), ("risk", dispatch.risk),
        ("diff_sha256", dispatch.diff_sha256), ("rules_digest", dispatch.rules_digest),
        ("fence", dispatch.fence if include_fence else None),
    ):
        if val is not None:
            ev[key] = val
    return ev


def _build_before_submit_receipt(dispatch: DispatchRecord, *, submit_point: Optional[str], reason: str) -> Dict[str, Any]:
    return {
        "kind": "before_submit_point", "lane": dispatch.lane, "lane_id": dispatch.lane, "task_id": dispatch.task_id,
        "node_id": dispatch.node_id, "attempt_id": dispatch.attempt_id, "submit_point": submit_point,
        "reached_submit_point": False, "submitted": False, "reason": reason,
    }


def _result_from_dispatch(dispatch: DispatchRecord, *, status: str, submitted: Optional[bool], retryable: bool, slot_kept: bool, **extra: Any) -> ExecutionResult:
    copied = {name: getattr(dispatch, name) for name in _LEDGER_COPY_FIELDS}
    return ExecutionResult(status=status, submitted=submitted, retryable=retryable, slot_kept=slot_kept, **copied, **extra)


def _stamp_event(ev: Dict[str, Any], *, readings_state: Optional[str] = None, sample_ref: Any = None, exit_code: Any = None) -> Dict[str, Any]:
    if readings_state in _READING_STATES:
        ev["readings_state"] = readings_state
    if sample_ref is not None:
        ev["sample_ref"] = sample_ref
    if exit_code is not None and _is_strict_int(exit_code):
        ev["exit_code"] = exit_code
    return ev


def _stamped_row(
    event_type: str, dispatch: DispatchRecord, ts: float, *, include_fence: bool, state: str, status: str,
    reason: Optional[str] = None, readings_state: Optional[str] = None, sample_ref: Any = None, exit_code: Any = None,
) -> Dict[str, Any]:
    ev = _base_ledger_event(event_type, dispatch, ts, include_fence=include_fence)
    ev.update(state=state, status=status)
    if reason is not None:
        ev["reason"] = reason
    return _stamp_event(ev, readings_state=readings_state, sample_ref=sample_ref, exit_code=exit_code)


def _emit_before_submit(
    ledger: Ledger, dispatch: DispatchRecord, ts: float, *, status: str, reason: str, submit_point: Optional[str],
    readings_state: Optional[str] = None, saturation: Optional[Dict[str, Any]] = None, exit_code: Optional[int] = None,
    clears_write_ahead: bool = False,
) -> ExecutionResult:
    ledger.append(_stamped_row(
        "receipt", dispatch, ts, include_fence=clears_write_ahead, state="before_submit_point",
        status="submit_not_started" if clears_write_ahead else status, reason=f"before_submit_point:{reason}",
        readings_state=readings_state, exit_code=exit_code,
    ))
    return _result_from_dispatch(
        dispatch, status=status, submitted=False, retryable=True, slot_kept=False, submit_point=submit_point, reason=reason,
        receipt=_build_before_submit_receipt(dispatch, submit_point=submit_point, reason=reason), saturation=saturation, exit_code=exit_code,
    )


def _emit_unknown_submitted(
    ledger: Ledger, dispatch: DispatchRecord, ts: float, *, submit_point: str, reason: str, readings_state: Optional[str] = None,
    saturation: Optional[Dict[str, Any]] = None, dispatch_id: Optional[str] = None, worktree_path: Optional[str] = None,
    workdir_path: Optional[str] = None, spec_file: Optional[str] = None, exit_code: Optional[int] = None, already_submitted: bool = False,
) -> ExecutionResult:
    events: List[Dict[str, Any]] = []
    if not already_submitted:
        events.append(_stamped_row("submit", dispatch, ts, include_fence=True, state="submitted", status="submitted", readings_state=readings_state, sample_ref=dispatch_id))
    events.append(_stamped_row(
        "unknown_submitted", dispatch, ts, include_fence=True, state="unknown_submitted", status="needs_you", reason=reason,
        readings_state=readings_state, sample_ref=dispatch_id, exit_code=exit_code,
    ))
    ledger.append_many(events)
    return _result_from_dispatch(
        dispatch, status="unknown_submitted", submitted=None, retryable=False, slot_kept=True, dispatch_id=dispatch_id,
        worktree_path=worktree_path, workdir_path=workdir_path, spec_file=spec_file, submit_point=submit_point,
        reason=reason, saturation=saturation, exit_code=exit_code,
    )


def _is_pre_exec_os_error(exc: OSError) -> bool:
    return exc.errno in (errno.ENOENT, errno.EACCES, errno.ENOTDIR, errno.EISDIR)


def _append_write_ahead_claim(ledger: Ledger, dispatch: DispatchRecord, lane_cfg: LaneConfig, readings_state: Optional[str], ts: float) -> None:
    """Persist durable write-ahead claim under ledger lock before invoking runner."""
    ledger.append(_stamped_row(
        "claim", dispatch, ts, include_fence=True, state="write_ahead", status="write_ahead",
        reason=_entry_binding_tag(lane_cfg.entry), readings_state=readings_state,
    ))


def _invoke_at_submit_point(
    *, prefix: str, cmd: Sequence[str], cwd: Optional[str], env: Mapping[str, str], timeout_s: float, dispatch: DispatchRecord,
    lane_cfg: LaneConfig, ledger: Ledger, runner: RunnerFn, saturation: Dict[str, Any], ts: float,
    worktree_path: Optional[str] = None, workdir_path: Optional[str] = None, spec_file: Optional[str] = None,
    pre_submit_check: Optional[Callable[[], Optional[str]]] = None,
) -> Tuple[Optional[CommandResult], Optional[ExecutionResult]]:
    """Append write-ahead claim then invoke lane entry with uniform pre-exec vs post-submit handling."""
    if pre_submit_check is not None:
        check_err = pre_submit_check()
        if check_err is not None:
            return None, _result_from_dispatch(dispatch, status="rejected", submitted=False, retryable=False, slot_kept=False, reason=check_err)
    _append_write_ahead_claim(ledger, dispatch, lane_cfg, saturation["state"], ts)
    dispatch_id = None
    try:
        return _invoke_runner(runner, cmd, cwd=cwd, env=env, timeout=timeout_s), None
    except subprocess.TimeoutExpired as exc:
        reason = f"{prefix}_timeout"
        if prefix == "worker_start":
            output = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else exc.stdout
            fields = orca_probe.parse_receipt_line(output)
            if fields is not None and _is_valid_dispatch_id(fields.get("dispatchId")):
                dispatch_id = fields["dispatchId"]
    except OSError as exc:
        if _is_pre_exec_os_error(exc):
            return None, _emit_before_submit(
                ledger, dispatch, ts, status="before_submit_point", reason=f"{prefix}_exec_failed", clears_write_ahead=True,
                submit_point=lane_cfg.submit_point, readings_state=saturation["state"], saturation=saturation,
            )
        reason = f"{prefix}_io_error"
    except Exception:
        reason = f"{prefix}_runner_error"
    return None, _emit_unknown_submitted(
        ledger, dispatch, ts, submit_point=lane_cfg.submit_point, reason=reason, readings_state=saturation["state"],
        saturation=saturation, dispatch_id=dispatch_id, worktree_path=worktree_path,
        workdir_path=workdir_path, spec_file=spec_file,
    )


def resolve_writer_node_id(
    events: Sequence[Mapping[str, Any]], review_node_id: str, *, node: Optional[Mapping[str, Any]] = None, state_dir: Optional[str] = None,
) -> Optional[str]:
    """Single resolver mapping a review node id to its bound implement writer node id."""
    if node is not None and _is_canonical_str(node.get("review_of")):
        return node["review_of"]
    for ev in reversed(events):
        if ev.get("type") == "graph_accepted" and ev.get("node") == review_node_id and _is_canonical_str(ev.get("writer_node_id")):
            return ev["writer_node_id"]
    if state_dir is None:
        return None
    for ev in reversed(events):
        if ev.get("type") != "handover" or not _is_canonical_str(ev.get("split_sha256")) or not _is_canonical_str(ev.get("node")):
            continue
        split_path = os.path.join(state_dir, "handover-splits", hashlib.sha256(ev["node"].encode("utf-8")).hexdigest() + ".json")
        try:
            raw = Path(split_path).read_bytes()
            if hashlib.sha256(raw).hexdigest() != ev["split_sha256"]:
                continue
            split_nodes = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(split_nodes, list):
            continue
        for item in split_nodes:
            review_of = item.get("review_of") if isinstance(item, Mapping) else None
            if isinstance(item, Mapping) and item.get("id") == review_node_id and item.get("type") == "review" and _is_canonical_str(review_of):
                return review_of
    return None


def _bound_writer_completed_pair(
    events: Sequence[Mapping[str, Any]], state_dir: str, review_node_id: str,
) -> Tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]]]:
    """Return (submit_ev, completed_receipt_ev) for a review node's bound writer when a valid commit is recorded."""
    writer_id = resolve_writer_node_id(events, review_node_id, state_dir=state_dir)
    if writer_id is None:
        return None, None
    sub_idx, sub_ev = -1, None
    for idx, ev in enumerate(events):
        if (ev.get("type") == "submit" and ev.get("node") == writer_id and ev.get("status") == "submitted"
                and ev.get("state") in (None, "submitted") and (ev.get("node_type") == "implement" or ev.get("placement") == LANE_IMPLEMENT)):
            sub_idx, sub_ev = idx, ev
    if sub_ev is None:
        return None, None
    task_id = sub_ev.get("graph") if _is_canonical_str(sub_ev.get("graph")) else sub_ev.get("feature")
    if not _is_canonical_str(task_id):
        return None, None
    assert isinstance(task_id, str)
    pending = {key: sub_ev.get(src) for key, src in (
        ("node", "node"), ("attempt", "attempt"), ("lane", "placement"), ("dispatch_id", "sample_ref"),
        ("node_type", "node_type"), ("fence", "fence"), ("repo", "repo"), ("sha", "sha"),
        ("submitted_lane", "lane"), ("submitted_agent", "agent"), ("submitted_family", "family"),
    )}
    latest_rec: Optional[Mapping[str, Any]] = None
    for _, ev in replay_activity(events, start=sub_idx + 1):
        if ev.get("node") == writer_id and ev.get("type") in ("unknown_submitted", "reject"):
            latest_rec = None
            continue
        if _is_bound_terminal_receipt(ev, pending, task_id):
            latest_rec = ev
    commit = None if latest_rec is None else latest_rec.get("commit")
    if latest_rec is None or latest_rec.get("status") != "completed" or latest_rec.get("exit_code") != 0:
        return None, None
    if _is_canonical_str(commit) and _HEX40_RE.match(commit.lower()):
        return sub_ev, latest_rec
    return None, None


def _bound_writer_tip_from_ledger(events: Sequence[Mapping[str, Any]], state_dir: str, review_node_id: str) -> Optional[str]:
    _, rec = _bound_writer_completed_pair(events, state_dir, review_node_id)
    return rec["commit"].lower() if rec is not None else None

def _is_adopted_claude_branch(sub_ev: Mapping[str, Any], rec_ev: Mapping[str, Any], branch: Any) -> bool:
    placement = sub_ev.get("placement") or rec_ev.get("placement")
    return (
        placement == "claude_cloud"
        and isinstance(branch, str)
        and branch.startswith("claude/")
        and _is_valid_branch_name(branch)
        and not _contains_sensitive_ledger_value(branch)
    )


_LOCAL_DEAD_TERMINAL_STATES: FrozenSet[str] = frozenset({
    "failed", "stopped", "errored", "dead", "cancelled", "canceled",
})
_STOPPED_WORKER_STATES: FrozenSet[str] = frozenset({
    "stopped", "dead", "failed", "errored", "cancelled", "canceled", "abandoned", "exited", "killed", "terminated",
})
_SETTLED_TERMINAL_WORKER_STATES: FrozenSet[str] = frozenset({
    "succeeded", "completed",
})
_DEAD_WORKER_LIVENESS: FrozenSet[str] = frozenset({
    "exited", "dead", "stopped", "terminated", "not_running",
})
_RECLAIMABLE_TERMINAL_STATES: FrozenSet[str] = frozenset({
    "reclaimable", "released",
})


def _has_released_terminal_state(
    result: Mapping[str, Any],
    worker: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Return True only when at least one terminalState is present and every present value is 'released'."""
    values: List[Any] = []
    if result.get("terminalState") is not None:
        values.append(result.get("terminalState"))
    eff_worker = worker if worker is not None else (
        result.get("worker") if isinstance(result.get("worker"), Mapping) else None
    )
    if eff_worker is not None and eff_worker.get("terminalState") is not None:
        values.append(eff_worker.get("terminalState"))
    projection = result.get("projection")
    resource = projection.get("resource") if isinstance(projection, Mapping) else None
    if isinstance(resource, Mapping) and resource.get("terminalState") is not None:
        values.append(resource.get("terminalState"))
    return bool(values) and all(_is_canonical_str(v) and v.lower() == _RELEASED_TERMINAL_STATE for v in values)


def is_dead_released_worker_show(
    result: Mapping[str, Any],
    *,
    expected_dispatch_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Return ``(True, norm_state)`` only when worker-show proves a dead terminal state AND terminalState='released'."""
    if not isinstance(result, Mapping):
        return False, None
    raw_did = _shown_dispatch_id(result)
    if expected_dispatch_id is not None and raw_did is not None and raw_did != expected_dispatch_id:
        return False, None
    raw_stage = _shown_field(result, "stage")
    if isinstance(raw_stage, str) and raw_stage.strip().lower() == "server_record":
        return False, None
    worker = result.get("worker") if isinstance(result.get("worker"), Mapping) else None
    if result.get("waitingOnHuman") is True or (worker is not None and worker.get("waitingOnHuman") is True):
        return False, None
    seen_liveness: Optional[str] = None
    for block in (result, worker):
        if not isinstance(block, Mapping) or block.get("liveness") is None:
            continue
        raw_lv = block["liveness"]
        if not _is_canonical_str(raw_lv):
            return False, None
        lv = raw_lv.lower()
        if lv not in _DEAD_WORKER_LIVENESS and lv != "unverifiable":
            return False, None
        if seen_liveness is not None and lv != seen_liveness:
            return False, None
        seen_liveness = lv
    top_state = result.get("state")
    nested_state = worker.get("state") if worker is not None else None
    states = [s for s in (top_state, nested_state) if s is not None]
    if not states or not all(_is_canonical_str(s) for s in states):
        return False, None
    norm_states = {s.lower() for s in states}
    if len(norm_states) != 1:
        return False, None
    norm_state = next(iter(norm_states))
    if norm_state not in _LOCAL_DEAD_TERMINAL_STATES:
        return False, None
    if not _has_released_terminal_state(result, worker):
        return False, None
    return True, norm_state


def _resolve_orca_worker_show_argv(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str] = None,
    config_dir: Optional[Union[str, Path]] = None,
) -> Optional[List[str]]:
    """Build ``orca orchestration worker-show`` argv for a local or remote-a Orca submit, else None."""
    dispatch_id = submit_event.get("sample_ref")
    if not _is_valid_dispatch_id(dispatch_id):
        return None
    from workro import orca_remote

    if orca_remote.is_orca_submit_event(submit_event):
        orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return None
        recorded_env, _ = orca_remote.parse_environment_binding(submit_event.get("reason"))
        eff_cfg = replace(orca_cfg, environment=recorded_env) if (recorded_env and recorded_env != orca_cfg.environment) else orca_cfg
        try:
            return orca_remote.build_worker_show_argv(eff_cfg, dispatch_id)
        except ValueError:
            return None

    if submit_event.get("placement") == "local_non_repo" or resolved_placement not in (None, "local"):
        return None
    try:
        orca_cmd = load_local_exec_config(config_dir=config_dir).orca_cmd
    except ExecLocalError:
        orca_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    return [
        orca_cmd,
        "orchestration",
        "worker-show",
        "--environment",
        orca_probe.LOCAL_ENVIRONMENT,
        "--dispatch",
        dispatch_id,
        "--json",
    ]


def _is_settled_terminal_worker(
    result: Mapping[str, Any],
    worker: Optional[Mapping[str, Any]],
    norm_state: str,
    liveness: Optional[str],
) -> bool:
    """Return True when a settled succeeded/completed worker has non-live liveness or reclaimable/released terminal state."""
    if norm_state not in _SETTLED_TERMINAL_WORKER_STATES:
        return False
    if worker is not None and worker.get("waitingOnHuman") is True:
        return False
    raw_stage = result.get("stage")
    if raw_stage is None and worker is not None:
        raw_stage = worker.get("stage")
    if not (_is_canonical_str(raw_stage) and raw_stage.lower() == "settled"):
        return False
    if liveness != "live":
        return True
    raw_terminal = result.get("terminalState")
    if raw_terminal is None and worker is not None:
        raw_terminal = worker.get("terminalState")
    return _is_canonical_str(raw_terminal) and raw_terminal.lower() in _RECLAIMABLE_TERMINAL_STATES


def verify_orca_worker_stopped(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    timeout_s: float = 15.0,
) -> Tuple[bool, str]:
    """Return ``(True, state)`` only when Orca positively confirms the worker is stopped, dead, or settled."""
    stopped, detail, _ = _read_orca_worker_stopped(
        submit_event, resolved_placement=resolved_placement, runner=runner, config_dir=config_dir, timeout_s=timeout_s,
    )
    return stopped, detail


def _read_orca_worker_stopped(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    timeout_s: float = 15.0,
) -> Tuple[bool, str, Optional[Mapping[str, Any]]]:
    """Run check (a): the dispatch's own ``worker-show``. Also return its result for the later checks."""
    dispatch_id = submit_event.get("sample_ref")
    argv = _resolve_orca_worker_show_argv(submit_event, resolved_placement=resolved_placement, config_dir=config_dir)
    if argv is None or not isinstance(dispatch_id, str):
        return False, "worker_status_unreadable", None
    active_runner = runner or default_runner
    try:
        res = _invoke_runner(active_runner, argv, cwd=None, env=_scrubbed_worker_env(), timeout=timeout_s)
    except Exception:
        return False, "worker_status_unreadable", None
    if res.returncode != 0:
        return False, "worker_status_unreadable", None
    doc = _try_parse_json_obj(res.stdout)
    if doc is None or doc.get("ok") is not True:
        return False, "worker_status_unreadable", None
    result = doc.get("result")
    if not isinstance(result, dict):
        return False, "worker_status_unreadable", None
    raw_did = result.get("dispatchId")
    if raw_did is None and isinstance(result.get("dispatch"), Mapping):
        raw_did = result["dispatch"].get("id")
    if raw_did is None and isinstance(result.get("worker"), Mapping):
        raw_did = result["worker"].get("dispatchId")
    if raw_did != dispatch_id:
        return False, "worker_status_dispatch_id_mismatch", result
    stage = result.get("stage")
    if isinstance(stage, str) and stage.strip().lower() == "server_record":
        return False, "worker_status_unverified", result
    if result.get("waitingOnHuman") is True:
        return False, "worker_still_live", result
    worker = result.get("worker") if isinstance(result.get("worker"), Mapping) else None
    raw_liveness = result.get("liveness")
    if raw_liveness is None and worker is not None:
        raw_liveness = worker.get("liveness")
    liveness: Optional[str] = None
    if raw_liveness is not None:
        if not _is_canonical_str(raw_liveness):
            return False, "worker_status_unreadable", result
        liveness = raw_liveness.lower()
    raw_state = result.get("state")
    if raw_state is None and worker is not None:
        raw_state = worker.get("state")
    if liveness is not None and liveness not in _DEAD_WORKER_LIVENESS:
        if _is_canonical_str(raw_state):
            norm_state = raw_state.lower()
            if _is_settled_terminal_worker(result, worker, norm_state, liveness):
                return True, norm_state, result
            if (
                liveness == "unverifiable"
                and norm_state in _STOPPED_WORKER_STATES
                and not (worker is not None and worker.get("waitingOnHuman") is True)
                and _has_released_terminal_state(result, worker)
            ):
                return True, norm_state, result
        return False, "worker_still_live", result
    if raw_state is not None:
        if not _is_canonical_str(raw_state):
            return False, "worker_status_unreadable", result
        norm_state = raw_state.lower()
        if norm_state in _STOPPED_WORKER_STATES:
            return True, norm_state, result
        if _is_settled_terminal_worker(result, worker, norm_state, liveness):
            return True, norm_state, result
        return False, "worker_still_live", result
    if liveness is not None:
        return True, liveness, result
    return False, "worker_status_unreadable", result

# ---------- Confirmed operator stop (workro stop, release --verify-stopped) ----------

_TERMINAL_TASK_STATUSES: FrozenSet[str] = frozenset({"completed", "failed", "cancelled", "canceled", "stopped"})
_RELEASED_TERMINAL_STATE = "released"
_WORKER_LIST_READS = 2
_IDENTITY_LOOKUP_LIMIT = 400
_IDENTITY_LOOKUP_SECONDS = 90.0
_IDENTITY_BUDGET_EXCEEDED = "orca_worker_list_identity_lookup_budget_exceeded"
_IDENTITY_MISSING = "orca_worker_list_identity_missing"

STOP_CONFIRMED = "confirmed"
STOP_WORKER_LIVE = "worker_live"
STOP_UNCONFIRMED = "unconfirmed"


def _orca_stop_target(
    submit_event: Mapping[str, Any],
    *,
    resolved_placement: Optional[str],
    config_dir: Optional[Union[str, Path]],
) -> Tuple[Optional[str], Optional[str], bool, float]:
    """Return ``(command, environment, remote, timeout_s)`` for the dispatch's Orca, or ``(None, None, ...)``."""
    from workro import orca_remote

    if orca_remote.is_orca_submit_event(submit_event):
        orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return None, None, True, 15.0
        recorded_env, _ = orca_remote.parse_environment_binding(submit_event.get("reason"))
        return orca_cfg.command, recorded_env or orca_cfg.environment, True, float(orca_cfg.timeouts.release_s)
    if submit_event.get("placement") == "local_non_repo" or resolved_placement not in (None, "local"):
        return None, None, False, 15.0
    try:
        orca_cmd = load_local_exec_config(config_dir=config_dir).orca_cmd
    except ExecLocalError:
        orca_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    return orca_cmd, orca_probe.LOCAL_ENVIRONMENT, False, 15.0


def _orca_json_call(runner: RunnerFn, argv: Sequence[str], *, env: Mapping[str, str], timeout_s: float) -> Optional[Dict[str, Any]]:
    """Run one Orca call; return its parsed document only on exit 0 with ``ok`` true."""
    try:
        res = _invoke_runner(runner, argv, cwd=None, env=env, timeout=timeout_s)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    doc = _try_parse_json_obj(res.stdout)
    if doc is None or doc.get("ok") is not True:
        return None
    return doc


def _canon(raw: Any) -> Optional[str]:
    return raw if _is_canonical_str(raw) else None


def _terminal_handle(raw: Any) -> Optional[str]:
    if isinstance(raw, Mapping):
        raw = raw.get("handle")
    return _canon(raw)


def _row_worktree_id(row: Mapping[str, Any]) -> Optional[str]:
    resource = row.get("resource")
    return _canon(resource.get("worktreeId")) if isinstance(resource, Mapping) else None


def _row_handles(row: Mapping[str, Any]) -> List[str]:
    return [h for h in (_canon(row.get("agentTerminalHandle")), _terminal_handle(row.get("terminal"))) if h is not None]


def _task_rows(result: Any) -> Optional[List[Any]]:
    if isinstance(result, list):
        return result
    if isinstance(result, Mapping) and isinstance(result.get("tasks"), list):
        return result["tasks"]
    return None


_STOP_ORCA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _is_valid_orca_id(raw: Any) -> bool:
    """Validate an Orca task or run id read back from Orca before it goes on an argv."""
    return isinstance(raw, str) and bool(_STOP_ORCA_ID_RE.fullmatch(raw)) and ".." not in raw


def _require_orca_ids(**ids: Any) -> None:
    for name, val in ids.items():
        if not _is_valid_orca_id(val):
            raise ValueError(f"invalid {name}")


def _stop_check_origin_worker_show_argv(command: str, dispatch_id: str) -> List[str]:
    """``worker-show`` on the caller's side (no ``--environment``): reads the origin taskId and runId."""
    from workro import orca_remote

    if not orca_remote._is_valid_token(dispatch_id):
        raise ValueError("invalid dispatch_id")
    return orca_remote._assert_safe_argv([command, "orchestration", "worker-show", "--dispatch", dispatch_id, "--json"])


def _stop_check_task_update_argv(command: str, task_id: str, run_id: str, *, status: str = "failed") -> List[str]:
    """``task-update`` on the caller's side (no ``--environment``)."""
    from workro import orca_remote

    _require_orca_ids(task_id=task_id, run_id=run_id, status=status)
    return orca_remote._assert_safe_argv([
        command, "orchestration", "task-update", "--id", task_id, "--status", status, "--run", run_id, "--json",
    ])


def _stop_check_task_list_argv(command: str, run_id: str) -> List[str]:
    """``task-list`` on the caller's side (no ``--environment``)."""
    from workro import orca_remote

    _require_orca_ids(run_id=run_id)
    return orca_remote._assert_safe_argv([command, "orchestration", "task-list", "--run", run_id, "--json"])


def _stop_check_environment(environment: str) -> str:
    from workro import orca_remote

    if environment == orca_probe.LOCAL_ENVIRONMENT:
        env_val, env_err = environment, None
    else:
        env_val, env_err = orca_remote.validate_environment(environment)
    if env_err or env_val is None:
        raise ValueError(env_err or "invalid_orca_environment")
    return env_val


def _stop_check_destination_worker_show_argv(command: str, environment: str, dispatch_id: str) -> List[str]:
    """``worker-show --full`` in the dispatch's environment: reads the destination runId and resource."""
    from workro import orca_remote

    env_val = _stop_check_environment(environment)
    if not orca_remote.is_valid_dispatch_id(dispatch_id):
        raise ValueError("invalid dispatch_id")
    return orca_remote._assert_safe_argv([
        command, "orchestration", "worker-show", "--environment", env_val, "--dispatch", dispatch_id, "--json", "--full",
    ])


def _stop_check_worker_list_argv(command: str, environment: str, run_id: str, *, cursor: Optional[str] = None) -> List[str]:
    """``worker-list --full`` for one run in the dispatch's environment, one page at a time."""
    from workro import orca_remote

    env_val = _stop_check_environment(environment)
    _require_orca_ids(run_id=run_id)
    argv = [command, "orchestration", "worker-list", "--environment", env_val, "--run", run_id, "--json", "--full"]
    if cursor is not None:
        if not orca_remote._is_valid_token(cursor):
            raise ValueError("invalid cursor")
        argv.extend(("--cursor", cursor))
    return orca_remote._assert_safe_argv(argv)


_BAD_PAGE = object()


def _worker_list_next_cursor(result: Mapping[str, Any]) -> Tuple[Any, bool]:
    """Return ``(next_cursor, has_more)`` from either page shape, or ``(_BAD_PAGE, True)``.

    The concise form carries ``result.nextCursor``; the ``--full`` form carries ``result.page.nextCursor``
    and ``result.page.hasMore``. Both shapes are read; a disagreement or an unreadable page block fails.
    """
    cursors = []
    more = False
    raw_top = result.get("nextCursor")
    if raw_top not in (None, ""):
        cursors.append(raw_top)
    if "hasMore" in result:
        if not isinstance(result["hasMore"], bool):
            return _BAD_PAGE, True
        more = more or result["hasMore"]
    page = result.get("page")
    if page is not None:
        if not isinstance(page, Mapping):
            return _BAD_PAGE, True
        raw_page = page.get("nextCursor")
        if raw_page not in (None, ""):
            cursors.append(raw_page)
        if "hasMore" in page:
            if not isinstance(page["hasMore"], bool):
                return _BAD_PAGE, True
            more = more or page["hasMore"]
    if not cursors:
        return None, more
    if any(c != cursors[0] for c in cursors) or not _is_canonical_str(cursors[0]):
        return _BAD_PAGE, True
    return cursors[0], True


def _read_worker_list(
    runner: RunnerFn, command: str, environment: str, run_id: str, *, timeout_s: float,
) -> Optional[List[Mapping[str, Any]]]:
    """One complete ``worker-list`` read: every page until no next cursor, else None."""
    rows: List[Mapping[str, Any]] = []
    cursor: Optional[str] = None
    seen_cursors: set = set()
    while True:
        try:
            argv = _stop_check_worker_list_argv(command, environment, run_id, cursor=cursor)
        except ValueError:
            return None
        doc = _orca_json_call(runner, argv, env=_scrubbed_worker_env(), timeout_s=timeout_s)
        result = doc.get("result") if doc is not None else None
        if not isinstance(result, Mapping) or not isinstance(result.get("workers"), list):
            return None
        if not all(isinstance(row, Mapping) for row in result["workers"]):
            return None
        rows.extend(result["workers"])
        nxt, more = _worker_list_next_cursor(result)
        if nxt is _BAD_PAGE:
            return None
        if nxt is None:
            # hasMore without a cursor means pages remain that cannot be read: not a complete read.
            return None if more else rows
        if not _is_canonical_str(nxt) or nxt in seen_cursors:
            return None
        seen_cursors.add(nxt)
        cursor = nxt


_UNCONFIRMED_SHOW_REASONS: Dict[str, str] = {
    "worker_status_unreadable": "orca_worker_show_failed",
    "worker_status_dispatch_id_mismatch": "orca_worker_show_dispatch_mismatch",
    "worker_status_unverified": "orca_worker_show_unverified",
}


def _shown_dispatch_id(result: Mapping[str, Any]) -> Any:
    raw = result.get("dispatchId")
    if raw is None and isinstance(result.get("dispatch"), Mapping):
        raw = result["dispatch"].get("id")
    if raw is None and isinstance(result.get("worker"), Mapping):
        raw = result["worker"].get("dispatchId")
    return raw


def _shown_field(result: Mapping[str, Any], name: str) -> Any:
    """Read a field from a worker-show result, at the top level or under ``dispatch`` / ``worker``."""
    raw = result.get(name)
    for nested in ("dispatch", "worker"):
        if raw is None and isinstance(result.get(nested), Mapping):
            raw = result[nested].get(name)
    return raw


def _shown_worktree_ids(result: Mapping[str, Any]) -> List[str]:
    found: List[str] = []
    projection = result.get("projection")
    for block in (
        result.get("terminalResource"),
        result.get("resource"),
        projection.get("resource") if isinstance(projection, Mapping) else None,
    ):
        if isinstance(block, Mapping) and _canon(block.get("worktreeId")) is not None:
            found.append(block["worktreeId"])
    return found


def _shown_resource_states(result: Mapping[str, Any]) -> List[Any]:
    projection = result.get("projection")
    resource = projection.get("resource") if isinstance(projection, Mapping) else None
    if isinstance(resource, Mapping) and resource.get("terminalState") is not None:
        return [resource.get("terminalState")]
    return []


def _identity_marker(block: Mapping[str, Any], *markers: str) -> bool:
    return any(isinstance(value, str) and value.strip().lower() in markers
               for value in (block.get("stage"), block.get("source"), block.get("status")))


def _identity_result(doc: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """Reject partial or cached observations even if a nested block contains a complete identity."""
    result = doc.get("result")
    if not isinstance(result, Mapping):
        return None
    # Include the terminal and resource blocks from which _shown_identity takes evidence.
    blocks = [doc, doc.get("meta"), result.get("meta"), result.get("server"), result.get("observation")]
    for parent in (result, result.get("dispatch"), result.get("worker")):
        if not isinstance(parent, Mapping):
            continue
        blocks.extend((parent, parent.get("terminal"), parent.get("terminalResource"), parent.get("resource")))
        projection = parent.get("projection")
        if isinstance(projection, Mapping):
            blocks.extend((projection, projection.get("resource")))

    flags = ("cached", "isCached", "fromCache", "cacheHit", "partial", "isPartial")
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if any(block.get(key) for key in flags) or _identity_marker(block, "cached", "cache", "partial"):
            return None
        if _identity_marker(block, "server_record") and block is not result and block is not result.get("worker"):
            return None
    return result


def _server_record(result: Mapping[str, Any]) -> bool:
    worker = result.get("worker")
    return _identity_marker(result, "server_record") or (
        isinstance(worker, Mapping) and _identity_marker(worker, "server_record")
    )


def _dispatch_field(result: Mapping[str, Any], name: str) -> Optional[str]:
    """Require the full dispatch and concise forms to agree when both are present."""
    dispatch = result.get("dispatch")
    nested = "id" if name == "dispatchId" else name
    value = result.get(name)
    if isinstance(dispatch, Mapping) and nested in dispatch:
        if name in result and value != dispatch[nested]:
            return None
        value = dispatch[nested]
    worker = result.get("worker")
    if name != "runId" and isinstance(worker, Mapping) and worker.get(name) not in (None, value):
        return None
    return _canon(value)


def _consistent_with_unmaterialized(record: Mapping[str, Any], dispatch_id: str, stage: Optional[str],
                                    task_id: Optional[str], *, concise: bool = False) -> bool:
    """Check every reported resource and activity against a worker that never started."""
    projection = record.get("projection")
    blocks = [record]
    while blocks:
        block = blocks.pop()
        if isinstance(block, Mapping):
            if concise and (block is record or block is record.get("worker")) and block.get("state", "failed") != "failed":
                return False
            if (block.get("dispatchId", dispatch_id) != dispatch_id or block.get("worktreeId") is not None
                    or block.get("taskId", task_id) != task_id or block.get("terminalState") is not None
                    or block.get("terminalHandle") is not None or block.get("agentTerminalHandle") is not None
                    or block.get("terminal") is not None):
                return False
            resource = block.get("resource")
            if resource is not None and (not isinstance(resource, Mapping) or resource.get("state") != "absent"
                                         or resource.get("reason") != "not_materialized"):
                return False
            if "observation" in block:
                observation = block["observation"]
                if (not isinstance(observation, Mapping) or observation.get("status") != "unattached"
                        or observation.get("exactWorker", False) is not False):
                    return False
            nested_projection = block.get("projection")
            if isinstance(nested_projection, Mapping):
                stages = nested_projection.get("stage", {})
                if (not isinstance(stages, Mapping) or stages.get("activity", "unknown") != "unknown"
                        or stages.get("worker", "failed") != "failed" or stages.get("dispatch", "failed") != "failed"
                        or nested_projection.get("outcome", "failed") != "failed"):
                    return False
            waiting = block.get("waitingOnHuman", False)
            if waiting is not False and waiting != "unknown":
                return False
            if "liveness" in block:
                value = block["liveness"]
                if block is projection:
                    if not isinstance(value, Mapping):
                        return False
                    missing = stage == "worktree_create" and value == {"verdict": "unverifiable", "reason": "missing_status"}
                    if not missing and value.get("verdict") not in ("dead", "exited"):
                        return False
                elif value not in ("dead", "exited") and not (concise and value == "unverifiable"):
                    return False
            blocks.extend(block.values())
        elif isinstance(block, list):
            blocks.extend(block)
    return True


def _unmaterialized_row(row: Mapping[str, Any], dispatch_id: str, stage: str, task_id: str) -> bool:
    return (row.get("workerState", "failed") == "failed" and row.get("dispatchStatus", "failed") == "failed"
            and _consistent_with_unmaterialized(row, dispatch_id, stage, task_id))


def _unmaterialized_task(result: Mapping[str, Any], dispatch_id: str) -> Optional[str]:
    """Return the task only for a verified full show of a dispatch that never acquired a worker."""
    dispatch, worker, projection = (result.get(key) for key in ("dispatch", "worker", "projection"))
    if not all(isinstance(block, Mapping) for block in (dispatch, worker, projection)) or _server_record(result):
        return None
    resource = projection.get("resource")
    if (dispatch.get("id") != dispatch_id or worker.get("dispatchId") != dispatch_id
            or projection.get("dispatchId") != dispatch_id or dispatch.get("status") != "failed"
            or worker.get("state") != "failed" or worker.get("stage") not in ("worktree_create", "released")
            or worker.get("effects") != [] or worker.get("residualResources") != []
            or not isinstance(resource, Mapping)):
        return None
    for block, keys in ((dispatch, ("assigneeHandle", "assigneePaneKey", "processIncarnation")),
                        (worker, ("agentTerminalHandle", "worktreeId")), (result, ("terminal", "terminalResource"))):
        if any(key not in block or block[key] is not None for key in keys):
            return None
    task = _dispatch_field(result, "taskId")
    if task is None or result.get("state", "failed") != "failed" or not _consistent_with_unmaterialized(
            result, dispatch_id, worker["stage"], task):
        return None
    return task


_StopIdentity = Tuple[str, str, str]
_ResolvedStopIdentity = Tuple[str, Optional[str], Optional[str]]
# Direct identities are triples. A routed entry keeps its origin binding even after verification.
_StopCacheEntry = Union[_StopIdentity, Dict[str, str]]
_StopIdentityCache = Dict[str, Dict[str, _StopCacheEntry]]


def _shown_identity(result: Mapping[str, Any], dispatch_id: str) -> Optional[_StopIdentity]:
    """Extract only a verified dispatch's immutable task, terminal handle and worktree."""
    if _server_record(result) or _shown_dispatch_id(result) != dispatch_id:
        return None
    blocks = [result]
    for key in ("dispatch", "worker"):
        if isinstance(result.get(key), Mapping):
            blocks.append(result[key])
    if any(block.get("dispatchId") not in (None, dispatch_id) for block in blocks):
        return None
    dispatch = result.get("dispatch")
    if isinstance(dispatch, Mapping) and dispatch.get("id") not in (None, dispatch_id):
        return None
    tasks = {block["taskId"] for block in blocks if _canon(block.get("taskId")) is not None}
    handles = {handle for block in blocks for handle in _row_handles(block)}
    worktrees = {wt for block in blocks for wt in _shown_worktree_ids(block)}
    worktrees.update(block["worktreeId"] for block in blocks if _canon(block.get("worktreeId")) is not None)
    if len(tasks) != 1 or len(handles) != 1 or len(worktrees) != 1:
        return None
    return tasks.pop(), handles.pop(), worktrees.pop()


def _origin_entry(result: Mapping[str, Any], dispatch_id: str, environment: str) -> Optional[_StopCacheEntry]:
    """A server record can bind a dispatch to another environment, but cannot prove its resources."""
    from workro import orca_remote

    if not _server_record(result):
        return _shown_identity(result, dispatch_id)
    server = result.get("server")
    if not isinstance(server, Mapping) or _dispatch_field(result, "dispatchId") != dispatch_id:
        return None
    destination, _ = orca_remote.validate_environment(server.get("environmentId"))
    task_id = _dispatch_field(result, "taskId")
    run_id = _dispatch_field(result, "runId")
    if destination is None or destination == environment or task_id is None or run_id is None:
        return None
    return {"taskId": task_id, "runId": run_id, "environmentId": destination}


def _load_stop_identities(path: Optional[Path]) -> _StopIdentityCache:
    """Take malformed cache entries as misses so they require a fresh worker-show."""
    from workro import orca_remote

    try:
        if path is None or not stat.S_ISREG(path.lstat().st_mode):
            return {}
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(cached, dict):
        return {}
    identities: _StopIdentityCache = {}
    binding_fields = {"environmentId", "runId", "taskId"}
    identity_fields = binding_fields | {"handle", "worktreeId"}
    for environment, entries in cached.items():
        # The old dispatch-only file has lists here, with no evidence of a source environment.
        if not isinstance(entries, dict):
            continue
        for did, entry in entries.items():
            if not orca_remote.is_valid_dispatch_id(did):
                continue
            if isinstance(entry, list) and len(entry) == 3 and all(_is_canonical_str(v) for v in entry):
                identities.setdefault(environment, {})[did] = (entry[0], entry[1], entry[2])
            elif isinstance(entry, dict) and set(entry) in (binding_fields, identity_fields):
                destination, _ = orca_remote.validate_environment(entry["environmentId"])
                if destination and destination != environment and all(_is_canonical_str(v) for v in entry.values()):
                    identities.setdefault(environment, {})[did] = entry
    return identities


class _StopIdentityLookups:
    """One lookup budget across all list reads. Both CLI callers hold the run's ledger lock."""

    def __init__(self, runner: RunnerFn, command: str, environment: str, run_id: str, timeout_s: float,
                 state_dir: Optional[Union[str, Path]]) -> None:
        self.runner = runner
        self.command = command
        self.environment = environment
        self.run_id = run_id
        # Local is a reserved selector. A saved remote selector can be a name or an id.
        self.environment_id = environment if environment == orca_probe.LOCAL_ENVIRONMENT else None
        self.timeout_s = timeout_s
        self.path = Path(state_dir) / "orca-stop-identities.json" if state_dir is not None else None
        self.identities: Optional[_StopIdentityCache] = None
        self.unmaterialized: Dict[str, Tuple[str, str]] = {}  # task and worker stage from this snapshot
        self.count = 0
        self.deadline: Optional[float] = None

    def _remember(self, dispatch_id: str, entry: _StopCacheEntry) -> None:
        assert self.identities is not None
        self.identities.setdefault(self.environment, {})[dispatch_id] = entry
        if self.path is not None:
            try:
                _atomic_write_bytes(str(self.path), json.dumps(self.identities).encode("utf-8"))
            except OSError:
                # Persistence only saves work on retry. Later snapshots still use the in-memory entry.
                pass

    def expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _call(self, argv: List[str]) -> Tuple[Optional[Mapping[str, Any]], str]:
        if self.count >= _IDENTITY_LOOKUP_LIMIT:
            return None, _IDENTITY_BUDGET_EXCEEDED
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + _IDENTITY_LOOKUP_SECONDS
        remaining = self.deadline - now
        if remaining <= 0:
            return None, _IDENTITY_BUDGET_EXCEEDED
        if argv[1:3] == ["orchestration", "worker-show"]:
            self.count += 1
        doc = _orca_json_call(self.runner, argv, env=_scrubbed_worker_env(), timeout_s=min(self.timeout_s, remaining))
        if self.expired():
            return None, _IDENTITY_BUDGET_EXCEEDED
        result = _identity_result(doc) if doc is not None else None
        return (result, "") if result is not None else (None, _IDENTITY_MISSING)

    def _show(self, environment: str, dispatch_id: str) -> Tuple[Optional[Mapping[str, Any]], str]:
        try:
            argv = _stop_check_destination_worker_show_argv(self.command, environment, dispatch_id)
        except ValueError:
            return None, _IDENTITY_MISSING
        return self._call(argv)

    def _check_unmaterialized(self, result: Mapping[str, Any], dispatch_id: str) -> Tuple[Optional[_ResolvedStopIdentity], str]:
        task = _unmaterialized_task(result, dispatch_id)
        if task is None:
            return None, _IDENTITY_MISSING
        self.unmaterialized[dispatch_id] = (task, result["worker"]["stage"])
        return (task, None, None), ""

    def _destination_identity(self, dispatch_id: str, binding: Dict[str, str]) -> Tuple[Optional[_ResolvedStopIdentity], str]:
        from workro import orca_remote

        if self.environment_id is None:
            argv = [self.command, "environment", "show", "--environment", self.environment, "--json"]
            result, reason = self._call(argv)
            if result is None:
                return None, reason
            saved = result.get("environment")
            if not isinstance(saved, Mapping):
                return None, _IDENTITY_MISSING
            self.environment_id, _ = orca_remote.validate_environment(saved.get("id"))
        destination = binding["environmentId"]
        if self.environment_id is None or destination == self.environment_id:
            return None, _IDENTITY_MISSING
        result, reason = self._show(destination, dispatch_id)
        if result is None:
            return None, reason
        if (_dispatch_field(result, "dispatchId") != dispatch_id
                or _dispatch_field(result, "taskId") != binding["taskId"]):
            return None, _IDENTITY_MISSING
        identity = _shown_identity(result, dispatch_id)
        if identity is None:
            return self._check_unmaterialized(result, dispatch_id)
        self._remember(dispatch_id, dict(binding, handle=identity[1], worktreeId=identity[2]))
        return identity, ""

    def resolve(self, row: Mapping[str, Any], *, final_read: bool) -> Tuple[Optional[_ResolvedStopIdentity], str]:
        dispatch_id = row["dispatchId"]
        if self.identities is None:
            self.identities = _load_stop_identities(self.path)
        cached = self.identities.get(self.environment, {}).get(dispatch_id)
        entry = cached
        if entry is None and dispatch_id not in self.unmaterialized:
            if final_read:
                return None, _IDENTITY_BUDGET_EXCEEDED
            result, reason = self._show(self.environment, dispatch_id)
            if result is None:
                return None, reason
            entry = _origin_entry(result, dispatch_id, self.environment)
            if entry is None:
                return self._check_unmaterialized(result, dispatch_id)

        # Recheck the binding on every snapshot, including cache hits and retries.
        if isinstance(entry, dict) and (entry["runId"] != self.run_id or row.get("runId") not in (None, self.run_id)
                                       or row.get("taskId") not in (None, entry["taskId"])):
            return None, _IDENTITY_MISSING
        if dispatch_id in self.unmaterialized:
            return (self.unmaterialized[dispatch_id][0], None, None), ""
        if cached is None:
            self._remember(dispatch_id, entry)
        if isinstance(entry, tuple):
            return entry, ""
        if "handle" in entry:
            return (entry["taskId"], entry["handle"], entry["worktreeId"]), ""
        if final_read:
            return None, _IDENTITY_BUDGET_EXCEEDED
        return self._destination_identity(dispatch_id, entry)


def confirm_orca_operator_stop(
    submit_event: Mapping[str, Any],
    *,
    end_task: bool = False,
    resolved_placement: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    config_dir: Optional[Union[str, Path]] = None,
    state_dir: Optional[Union[str, Path]] = None,
) -> Tuple[str, str]:
    """Check that an operator-stopped Orca writer is really gone.

    Returns ``(STOP_WORKER_LIVE, detail)`` when the dispatch's own worker-show reads it still running (a),
    ``(STOP_UNCONFIRMED, reason)`` when that worker-show cannot be read, ending its Orca task (G1) fails or a
    later check fails (the reason names the failed read or check), and
    ``(STOP_CONFIRMED, state)`` only when (a) the dispatch is stopped, (b) its origin task reads terminal,
    (c) no other unreleased dispatch shares its task, terminal handle or worktree in at least two complete
    worker-list reads, and (d) for remote placements its own resource is released.

    Only the stop command sets ``end_task`` to end the origin task before reading its status.
    """
    active_runner = runner or default_runner
    stopped, detail, shown = _read_orca_worker_stopped(
        submit_event, resolved_placement=resolved_placement, runner=active_runner, config_dir=config_dir,
    )
    dispatch_id = submit_event.get("sample_ref")
    command, environment, remote, timeout_s = _orca_stop_target(
        submit_event, resolved_placement=resolved_placement, config_dir=config_dir,
    )
    if command is None or environment is None or not isinstance(dispatch_id, str):
        if not stopped:
            return STOP_UNCONFIRMED, _UNCONFIRMED_SHOW_REASONS.get(detail, "orca_stop_target_unresolved")
        return STOP_UNCONFIRMED, "orca_stop_target_unresolved"
    lookups = _StopIdentityLookups(active_runner, command, environment, "", timeout_s, state_dir)
    unmaterialized_task = None
    if (detail in ("worker_still_live", "worker_status_unreadable", "failed")
            and _consistent_with_unmaterialized(shown or {}, dispatch_id, _shown_field(shown or {}, "stage"),
                                                _dispatch_field(shown or {}, "taskId"), concise=True)):
        argv = _resolve_orca_worker_show_argv(submit_event, resolved_placement=resolved_placement, config_dir=config_dir)
        if argv is not None:
            own_full_argv = [*argv, "--full"]
            result, _ = lookups._call(own_full_argv)
            if result is not None:
                unmaterialized_task = _unmaterialized_task(result, dispatch_id)
                if unmaterialized_task is not None:
                    stopped, detail = True, "failed"
    if not stopped:
        if detail in _UNCONFIRMED_SHOW_REASONS:
            return STOP_UNCONFIRMED, _UNCONFIRMED_SHOW_REASONS[detail]
        return STOP_WORKER_LIVE, detail
    # These calls target the originating runtime. Keep the caller's session identity and remove
    # the paired-runtime selectors that Orca uses when argv omits --environment.
    caller_env = dict(os.environ)
    caller_env.pop("ORCA_ENVIRONMENT", None)
    caller_env.pop("ORCA_PAIRING_CODE", None)
    try:
        show_argv = _stop_check_origin_worker_show_argv(command, dispatch_id)
    except ValueError:
        return STOP_UNCONFIRMED, "orca_origin_worker_show_failed"
    origin_doc = _orca_json_call(active_runner, show_argv, env=caller_env, timeout_s=timeout_s)
    origin = origin_doc.get("result") if origin_doc is not None else None
    if not isinstance(origin, Mapping):
        return STOP_UNCONFIRMED, "orca_origin_worker_show_failed"
    if origin.get("dispatchId") not in (None, dispatch_id):
        return STOP_UNCONFIRMED, "orca_origin_worker_show_failed"
    if unmaterialized_task is not None and not _consistent_with_unmaterialized(
            origin, dispatch_id, _shown_field(origin, "stage"), unmaterialized_task, concise=True):
        return STOP_UNCONFIRMED, "orca_origin_worker_show_failed"
    task_id, run_id = origin.get("taskId"), origin.get("runId")
    if not _is_valid_orca_id(task_id):
        return STOP_UNCONFIRMED, "orca_origin_task_id_missing"
    if not _is_valid_orca_id(run_id):
        return STOP_UNCONFIRMED, "orca_origin_run_id_missing"
    task_update_failed = False
    if end_task:
        try:
            update_argv = _stop_check_task_update_argv(command, task_id, run_id, status="failed")
        except ValueError:
            return STOP_UNCONFIRMED, "orca_task_update_failed"
        if _orca_json_call(active_runner, update_argv, env=caller_env, timeout_s=timeout_s) is None:
            task_update_failed = True
    try:
        list_argv = _stop_check_task_list_argv(command, run_id)
    except ValueError:
        return STOP_UNCONFIRMED, "orca_task_update_failed" if task_update_failed else "orca_task_list_failed"
    list_doc = _orca_json_call(active_runner, list_argv, env=caller_env, timeout_s=timeout_s)
    task_rows = _task_rows(list_doc.get("result")) if list_doc is not None else None
    if task_rows is None:
        return STOP_UNCONFIRMED, "orca_task_update_failed" if task_update_failed else "orca_task_list_failed"
    own_tasks = [row for row in task_rows if isinstance(row, Mapping) and row.get("id") == task_id]
    if not own_tasks:
        return STOP_UNCONFIRMED, "orca_task_update_failed" if task_update_failed else "orca_task_list_missing_task"
    for row in own_tasks:
        status = row.get("status")
        if not (_is_canonical_str(status) and status.lower() in _TERMINAL_TASK_STATUSES):
            return STOP_UNCONFIRMED, "orca_task_update_failed" if task_update_failed else "orca_task_not_terminal"

    # The dispatch's own run on the side that runs it. A remote dispatch lives in a destination run with
    # its own id on the remote server, so its full worker-show there names the run to list; a local
    # dispatch runs on the caller's side, in the origin run.
    task_ids = {task_id}
    if unmaterialized_task is not None:
        task_ids.add(unmaterialized_task)
    handles = {h for h in (_terminal_handle((shown or {}).get("terminal")), _terminal_handle(origin.get("terminal"))) if h}
    worktrees: set = set()
    process_states: List[Any] = []
    list_run_id = run_id
    if remote:
        try:
            dest_argv = _stop_check_destination_worker_show_argv(command, environment, dispatch_id)
        except ValueError:
            return STOP_UNCONFIRMED, "orca_destination_worker_show_failed"
        dest_doc = _orca_json_call(active_runner, dest_argv, env=_scrubbed_worker_env(), timeout_s=timeout_s)
        dest = dest_doc.get("result") if dest_doc is not None else None
        if not isinstance(dest, Mapping) or _shown_dispatch_id(dest) not in (None, dispatch_id):
            return STOP_UNCONFIRMED, "orca_destination_worker_show_failed"
        list_run_id = _shown_field(dest, "runId")
        if not _is_valid_orca_id(list_run_id):
            return STOP_UNCONFIRMED, "orca_destination_run_id_missing"
        dest_task = _shown_field(dest, "taskId")
        if _canon(dest_task) is not None:
            task_ids.add(dest_task)
        worktrees.update(_shown_worktree_ids(dest))
        process_states.extend(_shown_resource_states(dest))
    process_states.extend(_shown_resource_states(shown or {}))

    # Resolve sparse rows between complete reads. A new lookup after read two requires a final snapshot.
    lookups.run_id = list_run_id
    other_rows: List[Mapping[str, Any]] = []
    for read_number in range(1, _WORKER_LIST_READS + 2):
        rows = _read_worker_list(active_runner, command, environment, list_run_id, timeout_s=timeout_s)
        if rows is None:
            return STOP_UNCONFIRMED, "orca_worker_list_failed"
        own_rows = [row for row in rows if row.get("dispatchId") == dispatch_id]
        if len(own_rows) != 1:
            return STOP_UNCONFIRMED, "orca_worker_list_missing_dispatch"
        row = own_rows[0]
        if unmaterialized_task is not None:
            fresh, reason = lookups._call(own_full_argv)
            if fresh is None:
                return STOP_UNCONFIRMED, reason
            if (_unmaterialized_task(fresh, dispatch_id) != unmaterialized_task
                    or not _unmaterialized_row(row, dispatch_id, fresh["worker"]["stage"], unmaterialized_task)):
                return STOP_UNCONFIRMED, _IDENTITY_MISSING
        handle = _canon(row.get("agentTerminalHandle"))
        if handle is not None:
            handles.add(handle)
        wt = _row_worktree_id(row)
        if wt is not None:
            worktrees.add(wt)
        if row.get("terminalState") is not None:
            process_states.append(row.get("terminalState"))
        if read_number >= _WORKER_LIST_READS and unmaterialized_task is None:
            if not handles:
                return STOP_UNCONFIRMED, "orca_terminal_handle_missing"
            if not worktrees:
                return STOP_UNCONFIRMED, "orca_worktree_id_missing"

        # A later snapshot can reveal another handle or worktree for the stopped writer. Compare it
        # with every earlier unreleased row, including identities already resolved by worker-show.
        other_rows.extend(row for row in rows if row.get("dispatchId") != dispatch_id
                          and (row.get("terminalState") != _RELEASED_TERMINAL_STATE
                               or _canon(row.get("dispatchId")) in lookups.unmaterialized))
        before = lookups.count
        # Only the ids survive a snapshot. Each known absence needs another budgeted full show,
        # even on the final read where discovering a new sparse identity would require a fourth list.
        recheck = set(lookups.unmaterialized)
        lookups.unmaterialized.clear()
        for row in other_rows:
            other_dispatch = _canon(row.get("dispatchId"))
            other_task = _canon(row.get("taskId"))
            other_handles = _row_handles(row)
            other_worktree = _row_worktree_id(row)
            if other_task in task_ids or handles.intersection(other_handles) or other_worktree in worktrees:
                return STOP_UNCONFIRMED, "orca_successor_dispatch_live"
            if other_dispatch is None:
                return STOP_UNCONFIRMED, _IDENTITY_MISSING
            if other_dispatch in recheck or other_task is None or not other_handles or other_worktree is None:
                final_read = read_number > _WORKER_LIST_READS and other_dispatch not in recheck
                identity, reason = lookups.resolve(row, final_read=final_read)
                if identity is None:
                    return STOP_UNCONFIRMED, reason
                task, handle, worktree = identity
                if task in task_ids or handle in handles or worktree in worktrees:
                    return STOP_UNCONFIRMED, "orca_successor_dispatch_live"
                if other_dispatch in recheck and handle is not None:
                    return STOP_UNCONFIRMED, _IDENTITY_MISSING
                if handle is None:
                    stage = lookups.unmaterialized[other_dispatch][1]
                    if other_task != task or not _unmaterialized_row(row, other_dispatch, stage, task):
                        return STOP_UNCONFIRMED, _IDENTITY_MISSING
        if lookups.expired():
            return STOP_UNCONFIRMED, _IDENTITY_BUDGET_EXCEEDED
        if read_number >= _WORKER_LIST_READS and lookups.count - before == len(recheck):
            break
    if remote:
        if not process_states:
            return STOP_UNCONFIRMED, "orca_remote_process_state_missing"
        if any(state != _RELEASED_TERMINAL_STATE for state in process_states):
            return STOP_UNCONFIRMED, "orca_remote_process_present"
    return STOP_CONFIRMED, detail


__all__ = [n for n in globals() if not n.startswith("__")]
