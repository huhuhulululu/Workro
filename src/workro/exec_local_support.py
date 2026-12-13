from __future__ import annotations
from workro.exec_local_config import *
from workro.accept import _is_path_within_dir as _is_within_dir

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
        list(argv), cwd=cwd, env=dict(env) if env is not None else None, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, preexec_fn=preexec, check=False,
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


def _is_local_ledger_event(ev: Mapping[str, Any], route_placement: Optional[str]) -> bool:
    """Return True iff a ledger event belongs to local execution (fail closed if ambiguous)."""
    if isinstance(route_placement, str) and route_placement.strip():
        rp = route_placement.strip()
        return rp == "local" or rp in LOCAL_LANES or rp.startswith("local_")
    raw_pl = ev.get("placement")
    raw_ln = ev.get("lane")
    if isinstance(raw_pl, str) and raw_pl.strip():
        pl = raw_pl.strip()
        if pl == "local" or pl in LOCAL_LANES or pl.startswith("local_"):
            return True
        if isinstance(raw_ln, str) and raw_ln.strip():
            return False
        low = pl.lower()
        return not any(tok in low for tok in ("cloud", "vm", "remote"))
    if isinstance(raw_ln, str) and raw_ln.strip():
        ln = raw_ln.strip()
        if ln == "local" or ln in LOCAL_LANES or ln.startswith("local_"):
            return True
        low = ln.lower()
        return not any(tok in low for tok in ("cloud", "vm", "remote"))
    return True


_NON_SUBMITTED_UNKNOWN_REASONS: FrozenSet[str] = frozenset({"needs_human: no_eligible_review_lane"})


def _is_non_submitted_unknown_marker(ev: Mapping[str, Any]) -> bool:
    """True for routing-only unknown_submitted markers where no worker was ever submitted."""
    return (
        ev.get("type") == "unknown_submitted"
        and ev.get("reason") in _NON_SUBMITTED_UNKNOWN_REASONS
    )


def _is_unknown_receipt(ev: Mapping[str, Any]) -> bool:
    if ev.get("type") != "receipt":
        return False
    return ev.get("status") == "unknown" or ev.get("state") in ("unknown", "unknown_submitted")


def _count_local_submitted_unsettled(ledger: Ledger) -> Optional[int]:
    """Count distinct unsettled local attempts (submits + unknown) without double-counting."""
    try:
        events = ledger.read_events()
    except (LedgerError, OSError):
        return None

    routes_by_fence: Dict[Tuple[str, Any], str] = {}
    latest_route_by_node: Dict[str, Tuple[Any, str]] = {}
    pending_submits: List[Dict[str, Any]] = []
    local_unknown: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    remote_unknown: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

    def _route_pl(node: Any, fence: Any) -> Optional[str]:
        if not isinstance(node, str) or not node:
            return None
        if fence is not None and (node, fence) in routes_by_fence:
            return routes_by_fence[(node, fence)]
        latest = latest_route_by_node.get(node)
        if latest is not None and (fence is None or latest[0] is None or latest[0] == fence):
            return latest[1]
        return None

    def _match_pending(node: Any, task_id: Optional[str], attempt: Any, fence: Any) -> Optional[int]:
        if not isinstance(node, str) or not node:
            return None
        for idx, sub in enumerate(pending_submits):
            if sub["node"] != node:
                continue
            if task_id is not None and sub["task_id"] is not None and sub["task_id"] != task_id:
                continue
            if attempt is not None and sub["attempt"] is not None and sub["attempt"] != attempt:
                continue
            if fence is not None and sub["fence"] is not None and sub["fence"] != fence:
                continue
            return idx
        return None

    def _match_unknown_key(keys: Mapping[Tuple[Any, ...], Dict[str, Any]], node: Any, task_id: Optional[str], attempt: Any, fence: Any) -> Optional[Tuple[Any, ...]]:
        if not isinstance(node, str) or not node:
            return None
        for k in keys:
            if len(k) != 4:
                continue
            k_task, k_node, k_att, k_fence = k
            if k_node != node:
                continue
            if task_id is not None and k_task is not None and k_task != task_id:
                continue
            if attempt is not None and k_att is not None and k_att != attempt:
                continue
            if fence is not None and k_fence is not None and k_fence != fence:
                continue
            return k
        return None

    def _record_unknown(ev_obj: Mapping[str, Any], idx_val: int, node_val: Any, task_val: Optional[str], att_val: Any, fence_val: Any, prefix: str) -> None:
        matched_idx = _match_pending(node_val, task_val, att_val, fence_val)
        if matched_idx is not None:
            sub = pending_submits.pop(matched_idx)
            if sub["dispatch_id"] is None and ev_obj.get("sample_ref") is not None:
                sub["dispatch_id"] = ev_obj.get("sample_ref")
            target_map = local_unknown if sub["is_local"] else remote_unknown
            target_map[sub["attempt_key"]] = sub
            return
        for existing_map in (local_unknown, remote_unknown):
            existing_k = _match_unknown_key(existing_map, node_val, task_val, att_val, fence_val)
            if existing_k is not None:
                meta = existing_map[existing_k]
                if meta["dispatch_id"] is None and ev_obj.get("sample_ref") is not None:
                    meta["dispatch_id"] = ev_obj.get("sample_ref")
                if existing_k[0] is None and task_val is not None:
                    del existing_map[existing_k]
                    meta["task_id"] = task_val
                    existing_map[(task_val, existing_k[1], existing_k[2], existing_k[3])] = meta
                return
        is_local = _is_local_ledger_event(ev_obj, _route_pl(node_val, fence_val))
        key = (task_val, node_val, att_val, fence_val) if isinstance(node_val, str) and node_val else (prefix, idx_val)
        target_map = local_unknown if is_local else remote_unknown
        target_map[key] = {
            "attempt_key": key,
            "is_local": is_local,
            "node": node_val,
            "attempt": att_val,
            "lane": ev_obj.get("placement"),
            "dispatch_id": ev_obj.get("sample_ref"),
            "node_type": ev_obj.get("node_type"),
            "fence": fence_val,
            "repo": ev_obj.get("repo"),
            "sha": ev_obj.get("sha"),
            "task_id": task_val,
            "failed_receipt_seen": False,
        }

    def _is_terminal_receipt_for_unknown(ev_obj: Mapping[str, Any], unk: Mapping[str, Any], ev_task: Optional[str]) -> bool:
        if ev_obj.get("state") == "before_submit_point" or ev_obj.get("status") in ("before_submit_point", "backpressure"):
            return False
        if unk["node"] != ev_obj.get("node"):
            return False
        if unk["fence"] is not None and ev_obj.get("fence") != unk["fence"]:
            return False
        if unk["task_id"] is not None and ev_task is not None and unk["task_id"] != ev_task:
            return False
        if unk["attempt"] is not None and ev_obj.get("attempt") != unk["attempt"]:
            return False
        if unk["dispatch_id"] is not None:
            if ev_obj.get("sample_ref") != unk["dispatch_id"]:
                return False
            if isinstance(ev_task, str) and unk["task_id"] == ev_task:
                return _is_bound_terminal_receipt(ev_obj, unk, ev_task)
        if ev_obj.get("state") == "writer_unconfirmed":
            return False
        ec = ev_obj.get("exit_code")
        st, sv = ev_obj.get("status"), ev_obj.get("state")
        if st == "completed" and sv in (None, "completed") and _is_strict_int(ec) and ec == 0:
            return True
        if is_needs_human_receipt(ev_obj):
            return True
        if st == "failed" and sv in (None, "failed") and _is_strict_int(ec) and ec != 0:
            return True
        return False

    for idx, ev in enumerate(events):
        if not isinstance(ev, Mapping):
            return None
        ev_type = ev.get("type")
        if not isinstance(ev_type, str) or ev_type not in EVENT_TYPES:
            return None

        node = ev.get("node")
        fence = ev.get("fence")
        attempt = ev.get("attempt")
        task_id = ev.get("graph") if isinstance(ev.get("graph"), str) else (
            ev.get("feature") if isinstance(ev.get("feature"), str) else None
        )

        if ev_type == "route":
            pl = ev.get("placement")
            if isinstance(node, str) and node and isinstance(pl, str) and pl.strip():
                if fence is not None:
                    routes_by_fence[(node, fence)] = pl.strip()
                latest_route_by_node[node] = (fence, pl.strip())
            continue

        if ev_type in ("unknown_submitted", "dispatch_unknown"):
            if _is_non_submitted_unknown_marker(ev):
                continue
            _record_unknown(ev, idx, node, task_id, attempt, fence, "__unk__")
            continue

        if ev_type == "submit":
            if ev.get("status") not in (None, "submitted") or ev.get("state") not in (None, "submitted"):
                continue
            key = (task_id, node, attempt, fence) if isinstance(node, str) and node else ("__sub__", idx)
            if (
                _match_unknown_key(local_unknown, node, task_id, attempt, fence) is not None
                or _match_unknown_key(remote_unknown, node, task_id, attempt, fence) is not None
            ):
                continue
            if any(sub["attempt_key"] == key for sub in pending_submits):
                continue
            pending_submits.append({
                "attempt_key": key,
                "is_local": _is_local_ledger_event(ev, _route_pl(node, fence)),
                "node": node,
                "attempt": attempt,
                "lane": ev.get("placement"),
                "dispatch_id": ev.get("sample_ref"),
                "node_type": ev.get("node_type"),
                "fence": fence,
                "repo": ev.get("repo"),
                "sha": ev.get("sha"),
                "task_id": task_id,
                "failed_receipt_seen": False,
            })
            continue

        if ev_type == "worker_release":
            for sidx, sub in enumerate(pending_submits):
                if _is_bound_worker_release(ev, sub):
                    pending_submits.pop(sidx)
                    break
            for unk_map in (local_unknown, remote_unknown):
                for uk, unk in list(unk_map.items()):
                    if _is_bound_worker_release(ev, unk) or (
                        ev.get("status") == "operator_override"
                        and unk["node"] == node
                        and (unk["fence"] is None or fence == unk["fence"])
                    ):
                        del unk_map[uk]
                        break
            continue

        if ev_type != "receipt":
            continue

        if _is_unknown_receipt(ev):
            _record_unknown(ev, idx, node, task_id, attempt, fence, "__unk_rec__")
            continue

        matched_pending = False
        if isinstance(task_id, str):
            for sidx, sub in enumerate(pending_submits):
                if sub["task_id"] == task_id and _is_bound_terminal_receipt(ev, sub, task_id):
                    pending_submits.pop(sidx)
                    matched_pending = True
                    break
                if sub["task_id"] == task_id and _is_bound_failed_receipt_for_release(ev, sub):
                    sub["failed_receipt_seen"] = True
                    matched_pending = True
                    break
        if matched_pending:
            continue
        for unk_map in (local_unknown, remote_unknown):
            settled_uk = None
            for uk, unk in unk_map.items():
                if _is_terminal_receipt_for_unknown(ev, unk, task_id):
                    settled_uk = uk
                    break
                if isinstance(task_id, str) and unk["task_id"] == task_id and _is_bound_failed_receipt_for_release(ev, unk):
                    unk["failed_receipt_seen"] = True
                    break
            if settled_uk is not None:
                del unk_map[settled_uk]
                break

    return len(local_unknown) + sum(1 for sub in pending_submits if sub["is_local"])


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
        snap = readings.snapshot(
            now=now, parsed_limits=limits, capacity_script=capacity_script, orca_cmd=orca_cmd, run_cmd=_readings_run_cmd,
            readings_map_path=Path(readings_map_path) if readings_map_path is not None else None, include_accounts=False,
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

def _read_findings_usage(findings_file: str, state_dir: str) -> Any:
    data, err = _read_regular_bytes_nofollow(Path(os.path.realpath(findings_file)), max_bytes=MAX_REPORT_ARTIFACT_BYTES, anchor_dir=Path(os.path.realpath(state_dir)))
    doc = _try_parse_json_obj(data.decode("utf-8", "replace")) if (err is None and data is not None) else None
    return doc.get("usage") if doc is not None else None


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
    try:
        return _invoke_runner(runner, cmd, cwd=cwd, env=env, timeout=timeout_s), None
    except subprocess.TimeoutExpired:
        reason = f"{prefix}_timeout"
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
        saturation=saturation, worktree_path=worktree_path, workdir_path=workdir_path, spec_file=spec_file,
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
    )}
    latest_rec: Optional[Mapping[str, Any]] = None
    for ev in events[sub_idx + 1 :]:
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

def _remote_writer_branch(sub_ev: Optional[Mapping[str, Any]], rec_ev: Optional[Mapping[str, Any]]) -> Optional[str]:
    if sub_ev is None or rec_ev is None or sub_ev.get("worktree_path") is not None or sub_ev.get("placement") in LOCAL_LANES or sub_ev.get("placement") == "local": return None
    sub_b, rec_b = sub_ev.get("branch"), rec_ev.get("branch")
    branch = None if (sub_b is not None and rec_b is not None and sub_b != rec_b) else (rec_b if rec_b is not None else sub_b)
    return branch if _is_valid_branch_name(branch) else None

__all__ = [n for n in globals() if not n.startswith("__")]
