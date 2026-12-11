from __future__ import annotations
from workro.exec_local_config import *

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

__all__ = [n for n in globals() if not n.startswith("__")]
