from __future__ import annotations
from workro import accept_core, gateway_usage
from workro.accept import path_within_owned_files
from workro.exec_local_support import *

# ---------- Async Worker Report Collection (for accept.py) ----------

def _resolve_cmds_for_report(
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]],
    config_dir: Optional[Union[str, Path]],
) -> Tuple[str, str, Mapping[str, str]]:
    if isinstance(exec_config, LocalExecConfig):
        return exec_config.orca_cmd, exec_config.git_cmd, exec_config.repos
    if isinstance(exec_config, Mapping):
        parsed = _parse_local_exec_config_doc(exec_config)
        return parsed.orca_cmd, parsed.git_cmd, parsed.repos
    try:
        loaded = load_local_exec_config(config_dir=config_dir)
        return loaded.orca_cmd, loaded.git_cmd, loaded.repos
    except ExecLocalError:
        env_orca = (os.environ.get("ORCA_CLI_COMMAND") or "").strip()
        return (env_orca if env_orca else "orca"), "git", {}


_CONFIRMED_RELEASE_STATES: FrozenSet[str] = frozenset({"released", "already_released"})
_RELEASE_STATE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_CLEANUP_CMD_ERRORS: FrozenSet[str] = frozenset({"nonzero", "timeout", "failed"})


def _safe_release_state_token(raw_state: str) -> str:
    if not _RELEASE_STATE_TOKEN_RE.fullmatch(raw_state) or _contains_sensitive_ledger_value(raw_state):
        return "invalid"
    # The ledger has broader secret-shape checks than the input validator.
    # Normalize separators before recording a state in a reason so an Orca
    # state such as a short secret-shaped token remains safe to persist.
    safe_state = raw_state.replace("-", "_")
    if not _contains_sensitive_ledger_value(safe_state):
        return safe_state
    return "invalid"


def _check_worker_release_output(stdout: str, dispatch_id: str) -> Optional[str]:
    doc = _try_parse_json_obj(stdout)
    if doc is None:
        return None
    result = doc.get("result")
    raw_state: Any = None
    raw_did: Any = None
    if isinstance(result, Mapping):
        raw_did = result.get("dispatchId")
        raw_state = result.get("state")
    dispatch_mismatch = raw_did is not None and raw_did != dispatch_id
    if raw_state is None:
        return "dispatch_mismatch" if dispatch_mismatch else None
    if not _is_canonical_str(raw_state):
        return "dispatch_mismatch_invalid_state" if dispatch_mismatch else "invalid_state"
    state_token = _safe_release_state_token(raw_state)
    if dispatch_mismatch:
        return f"dispatch_mismatch_state_{state_token}"
    if doc.get("ok") is not True:
        return f"not_ok_state_{state_token}"
    if raw_state in _CONFIRMED_RELEASE_STATES:
        return None
    return f"state_{state_token}"


def _run_cleanup_cmd(
    runner: RunnerFn,
    argv: Sequence[str],
) -> Tuple[Optional[int], str, Optional[str]]:
    try:
        res = _invoke_runner(runner, argv, cwd=None, env=_scrubbed_worker_env(), timeout=15.0)
        return res.returncode, res.stdout, (None if res.returncode == 0 else "nonzero")
    except subprocess.TimeoutExpired:
        return None, "", "timeout"
    except (OSError, ExecLocalError, Exception):
        return None, "", "failed"


def _invoke_cleanup_cmd(
    runner: RunnerFn,
    argv: Sequence[str],
) -> Tuple[Optional[int], Optional[str]]:
    rc, _stdout, err = _run_cleanup_cmd(runner, argv)
    return rc, err


def _invoke_worker_release(
    runner: RunnerFn,
    argv: Sequence[str],
    dispatch_id: str,
) -> Tuple[Optional[int], Optional[str]]:
    rc, stdout, err = _run_cleanup_cmd(runner, argv)
    if err is not None:
        return rc, err
    return rc, _check_worker_release_output(stdout, dispatch_id)


def _worktree_has_git_entry(worktree_path: Optional[str]) -> bool:
    if not _is_canonical_str(worktree_path) or not os.path.isabs(worktree_path):
        return False
    try:
        st = os.lstat(worktree_path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return os.path.lexists(os.path.join(os.path.realpath(worktree_path), ".git"))
    return stat.S_ISDIR(st.st_mode) and os.path.lexists(os.path.join(worktree_path, ".git"))


# ---------- Engine Commit of Uncommitted Local Writer Changes ----------

UNCOMMITTED_OUTSIDE_SCOPE = "uncommitted_outside_scope"
WORKTREE_STATE_UNREADABLE = "worktree_state_unreadable"
ENGINE_COMMIT_FAILED = "engine_commit_failed"

_ENGINE_COMMIT_MESSAGE = "Commit the local writer changes."
_ENGINE_COMMIT_NAME = "Workro"
_ENGINE_COMMIT_EMAIL = "".join(("workro", "@", "example.invalid"))
_ENGINE_GIT_TIMEOUT_S = 120.0
_ENGINE_ARGV_CHUNK = 200
# Command-line overrides: no hook, monitor, signer, or transport configured for the worktree may run.
_ENGINE_GIT_OVERRIDES = (
    f"core.hooksPath={os.devnull}", "core.fsmonitor=false", "commit.gpgSign=false", "protocol.allow=never",
    "protocol.ext.allow=never", "submodule.recurse=false", "core.safecrlf=false", "core.fsync=all",
    "i18n.commitEncoding=UTF-8",
)
_UNMERGED_STATUS = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


class _EngineGitError(Exception):
    """An engine git step failed or returned output that cannot be trusted."""


class _EngineGit:
    """Isolated git calls inside one writer worktree; never runs a program named by its configuration."""

    def __init__(self, runner: RunnerFn, git_cmd: str, worktree: str) -> None:
        self.runner, self.git_cmd, self.worktree = runner, git_cmd, worktree
        clean = _clean_git_env()
        self.env = {k: v for k, v in clean.items() if not k.startswith("GIT_") or k in accept_core._GIT_ISOLATION_ENV}
        self.env.update({
            "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_LITERAL_PATHSPECS": "1",
            "GIT_AUTHOR_NAME": _ENGINE_COMMIT_NAME, "GIT_AUTHOR_EMAIL": _ENGINE_COMMIT_EMAIL,
            "GIT_COMMITTER_NAME": _ENGINE_COMMIT_NAME, "GIT_COMMITTER_EMAIL": _ENGINE_COMMIT_EMAIL,
        })
        self._disable_filters()

    def run(self, *args: str, index: Optional[str] = None, ok_codes: Tuple[int, ...] = (0,), exact: bool = True) -> CommandResult:
        argv = [self.git_cmd, "-C", self.worktree]
        for override in _ENGINE_GIT_OVERRIDES:
            argv += ["-c", override]
        env = self.env if index is None else {**self.env, "GIT_INDEX_FILE": index}
        try:
            res = _invoke_runner(self.runner, [*argv, *args], cwd=None, env=env, timeout=_ENGINE_GIT_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError, ValueError, ExecLocalError) as exc:
            raise _EngineGitError(f"git {args[0]} did not run") from exc
        # U+FFFD marks bytes the runner could not decode, so a path or name in the output is not exact.
        if res.returncode not in ok_codes or (exact and "\ufffd" in res.stdout):
            raise _EngineGitError(f"git {args[0]} failed")
        return res

    def records(self, *args: str, index: Optional[str] = None, exact: bool = True) -> List[str]:
        out = self.run(*args, index=index, exact=exact).stdout
        if out and not out.endswith("\x00"):
            raise _EngineGitError(f"git {args[0]} returned a truncated list")
        return out.split("\x00")[:-1]

    def object_id(self, *args: str, index: Optional[str] = None) -> str:
        oid = self.run(*args, index=index).stdout.strip()
        if not _HEX40_RE.match(oid):
            raise _EngineGitError(f"git {args[0]} did not return an object id")
        return oid.lower()

    def _disable_filters(self) -> None:
        """Blank every configured clean/smudge/process driver; `git config` itself runs none of them."""
        listed = self.run("config", "--null", "--name-only", "--get-regexp", r"^filter\.", ok_codes=(0, 1)).stdout
        drivers = sorted({key.rsplit(".", 1)[0] for key in listed.split("\x00") if key.count(".") >= 2})
        pairs = [(f"{drv}.{var}", val) for drv in drivers for var, val in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false"))]
        self.env["GIT_CONFIG_COUNT"] = str(len(pairs))
        for idx, (key, val) in enumerate(pairs):
            self.env[f"GIT_CONFIG_KEY_{idx}"], self.env[f"GIT_CONFIG_VALUE_{idx}"] = key, val


def _list_worktree_changes(git: _EngineGit) -> List[Tuple[str, Tuple[str, ...]]]:
    """List non-ignored changes as (status code, every path the entry names)."""
    res = git.run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=no", "--ignore-submodules=dirty")
    if "could not open" in res.stderr or (res.stdout and not res.stdout.endswith("\x00")):
        raise _EngineGitError("git status is incomplete")
    changes: List[Tuple[str, Tuple[str, ...]]] = []
    fields = iter(res.stdout.split("\x00")[:-1])
    for field in fields:
        code, path = field[:2], field[3:]
        if len(field) < 4 or field[2] != " " or not (code == "??" or set(code) <= set(" MTADRCU")):
            raise _EngineGitError("git status returned an unknown entry")
        paths = (path,)
        if "R" in code or "C" in code:
            origin = next(fields, "")
            if not origin:
                raise _EngineGitError("git status returned a rename without its origin")
            paths = (path, origin)
        changes.append((code, paths))
    # git status would inspect a populated submodule under that submodule's own configuration, so look inside separately.
    for rec in git.records("ls-files", "--stage", "-z", exact=False):
        meta, _, path = rec.partition("\t")
        sub = os.path.join(git.worktree, path)
        if meta.startswith("160000 ") and os.path.lexists(os.path.join(sub, ".git")):
            if _list_worktree_changes(_EngineGit(git.runner, git.git_cmd, sub)):
                changes.append(("??", (path + "/",)))
    return changes


def _present_in_worktree(root: str, path: str) -> Optional[os.stat_result]:
    """lstat a listed path; None when the worktree no longer has a file, symlink, or submodule there."""
    parts = path.split("/")
    if any(os.path.islink(os.path.join(root, *parts[:n])) for n in range(1, len(parts))):
        return None
    full = os.path.join(root, *parts)
    try:
        st = os.lstat(full)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return None if stat.S_ISDIR(st.st_mode) and not os.path.lexists(os.path.join(full, ".git")) else st


def _build_changed_tree(git: _EngineGit, base: str, paths: Sequence[str], index: str) -> str:
    """Write base plus the worktree content of paths as a tree, using a private index so staged content is ignored."""
    def chunks(items: Sequence[str]) -> List[Sequence[str]]:
        return [items[i:i + _ENGINE_ARGV_CHUNK] for i in range(0, len(items), _ENGINE_ARGV_CHUNK)]

    git.run("read-tree", base, index=index)
    present = {path: st for path in paths for st in (_present_in_worktree(git.worktree, path),) if st is not None}
    for batch in chunks([p for p in paths if p not in present]):
        git.run("update-index", "--force-remove", "--", *batch, index=index)
    for batch in chunks(list(present)):
        git.run("update-index", "--add", "--replace", "--", *batch, index=index)
    # Record the exact file bytes, also where git would have normalized line endings.
    for batch in chunks([p for p, st in present.items() if stat.S_ISREG(st.st_mode)]):
        staged = {rec.partition("\t")[2]: rec.split(" ", 2)[:2] for rec in git.records("ls-files", "--stage", "-z", "--", *batch, index=index)}
        blobs = git.run("hash-object", "-w", "--no-filters", "--", *batch).stdout.split()
        if len(blobs) != len(batch) or not all(_HEX40_RE.match(b) for b in blobs) or not set(batch) <= set(staged):
            raise _EngineGitError("changed files were not all recorded")
        fixes = [arg for p, blob in zip(batch, blobs) if staged[p][1] != blob for arg in ("--cacheinfo", f"{staged[p][0]},{blob},{p}")]
        if fixes:
            git.run("update-index", *fixes, index=index)
    tree = git.object_id("write-tree", index=index)
    changed = git.records("diff-tree", "-r", "-z", "--name-only", "--no-renames", "--ignore-submodules=none", base, tree)
    if not changed or not set(changed) <= set(paths):
        raise _EngineGitError("tree does not hold exactly the listed changes")
    return tree


def _create_engine_commit(git: _EngineGit, base: str, paths: Sequence[str]) -> str:
    """Put exactly one commit of paths on the current branch, or raise with the branch still at base."""
    branch = git.run("symbolic-ref", "-q", "HEAD").stdout.strip()
    if not branch.startswith("refs/heads/"):
        raise _EngineGitError("worktree HEAD is not on a branch")
    scratch = tempfile.mkdtemp(prefix="workro-engine-commit-")
    try:
        tree = _build_changed_tree(git, base, paths, os.path.join(scratch, "index"))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    commit = git.object_id("commit-tree", "--no-gpg-sign", tree, "-p", base, "-m", _ENGINE_COMMIT_MESSAGE)
    try:
        git.run("update-ref", "-m", f"commit: {_ENGINE_COMMIT_MESSAGE}", branch, commit, base)
    except _EngineGitError:
        pass  # The ref itself decides below whether the update landed.
    try:
        if git.run("rev-list", "--parents", "-n", "1", "HEAD", "--").stdout.lower().split() != [commit, base]:
            raise _EngineGitError("branch does not end on the engine commit")
    except _EngineGitError:
        try:
            git.run("update-ref", branch, base, commit)  # Only moves a branch that sits on the engine commit.
        except _EngineGitError:
            pass
        raise
    try:
        git.run("read-tree", "--reset", commit)  # Keep the writer's own index in step; the commit stands without it.
    except _EngineGitError:
        pass
    return commit


def _settle_uncommitted_changes(
    execution: ExecutionResult, base: str, *, state_dir: str, runner: RunnerFn, git_cmd: str,
) -> Tuple[str, Optional[str]]:
    """Commit a writer's uncommitted allowed changes. Returns (tip, failure reason); a clean tree keeps tip == base."""
    assert execution.worktree_path is not None
    try:
        git = _EngineGit(runner, git_cmd, execution.worktree_path)
        changes = _list_worktree_changes(git)
    except (_EngineGitError, OSError):
        return base, WORKTREE_STATE_UNREADABLE
    if not changes:
        return base, None
    owned = _read_owned_list(state_dir, execution)
    if owned is None:
        return base, WORKTREE_STATE_UNREADABLE
    paths = sorted({path for _code, named in changes for path in named})
    if any(code in _UNMERGED_STATUS for code, _named in changes) or not all(path_within_owned_files(p, owned) for p in paths):
        return base, UNCOMMITTED_OUTSIDE_SCOPE
    try:
        return _create_engine_commit(git, base, paths), None
    except (_EngineGitError, OSError):
        return base, ENGINE_COMMIT_FAILED


_KNOWN_REMOTE_PLACEMENTS: FrozenSet[str] = frozenset({
    "remote-a",
    "vm_pro",
    "agy_cloud",
    "cursor_cloud",
    "claude_cloud",
})


def _refuse_remote_report_reason(
    execution: ExecutionResult,
    sub_ev: Optional[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    *,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
) -> Optional[str]:
    """Refuse local worker report recording for any remote execution (collect + ls-remote required)."""
    from . import orca_remote

    is_orca = orca_remote.is_orca_submit_event(sub_ev) or (
        execution.lane == orca_remote.PLACEMENT and execution.agent in orca_remote.SUPPORTED_AGENTS
    )
    if is_orca:
        if config_dir is None and isinstance(exec_config, Mapping) and "orca" in exec_config:
            orca_cfg = orca_remote.coerce_valid_config(exec_config.get("orca"))
            orca_err = None if orca_cfg is not None else "remote_a_orca_unconfigured"
        else:
            orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return "remote_a_orca_unconfigured"
        return "remote_collect_required"

    if isinstance(sub_ev, Mapping):
        sub_pl = sub_ev.get("placement")
        if (
            isinstance(sub_pl, str)
            and sub_pl.strip()
            and sub_pl != "local"
            and sub_pl not in LOCAL_LANES
            and (_is_canonical_str(sub_ev.get("lane")) or sub_pl in _KNOWN_REMOTE_PLACEMENTS)
        ):
            return "remote_collect_required"

    if execution.lane in _KNOWN_REMOTE_PLACEMENTS:
        return "remote_collect_required"

    route_ev = next(
        (
            ev for ev in reversed(events)
            if ev.get("type") == "route"
            and ev.get("node") == execution.node_id
            and (execution.fence is None or ev.get("fence") in (None, execution.fence))
            and (execution.attempt_id is None or ev.get("attempt") in (None, execution.attempt_id))
        ),
        None,
    )
    if isinstance(route_ev, Mapping):
        rpl = route_ev.get("placement")
        if isinstance(rpl, str) and rpl.strip() and rpl != "local" and rpl not in LOCAL_LANES:
            return "remote_collect_required"
    return None


def record_worker_report(
    execution: ExecutionResult,
    report: Optional[Mapping[str, Any]],
    *,
    ledger: Ledger,
    report_path: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    exec_config: Optional[Union[LocalExecConfig, Mapping[str, Any]]] = None,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
    gateway_runner: Optional[gateway_usage.RunnerFn] = None,
) -> ExecutionResult:
    """Record a submitted local worker's report into the ledger, copy report_path into state_dir,
    and release the Orca worker.

    Never writes an ``accept`` event. Any missing, timed-out, lost, or mismatched report
    after submission transitions to ``unknown_submitted`` (never retried, slot kept).
    """
    if not isinstance(execution, ExecutionResult):
        raise TypeError("execution must be an ExecutionResult")
    if not isinstance(ledger, Ledger):
        raise TypeError("ledger must be a workro.ledger.Ledger instance")
    if execution.status != "submitted" or execution.submitted is not True or not execution.dispatch_id:
        raise ExecLocalError("record_worker_report requires an active submitted execution", code="not_submitted")

    ts = _resolve_now(now)
    assert execution.lane is not None
    assert execution.node_id is not None
    assert execution.task_id is not None
    assert execution.attempt_id is not None
    assert execution.node_type is not None
    assert execution.agent is not None
    assert execution.model is not None
    assert execution.effort is not None
    assert execution.account_handle is not None
    assert execution.family is not None

    try:
        ledger_events = ledger.read_events()
    except (LedgerError, OSError):
        ledger_events = []
    sub_ev = next(
        (
            ev for ev in reversed(ledger_events)
            if ev.get("type") == "submit"
            and ev.get("node") == execution.node_id
            and ev.get("attempt") == execution.attempt_id
            and ev.get("sample_ref") == execution.dispatch_id
            and (execution.fence is None or ev.get("fence") in (None, execution.fence))
        ),
        None,
    )
    if remote_refuse := _refuse_remote_report_reason(
        execution, sub_ev, ledger_events, exec_config=exec_config, config_dir=config_dir
    ):
        return replace(
            execution,
            status="rejected",
            submitted=True,
            retryable=False,
            slot_kept=True,
            reason=remote_refuse,
        )

    def _build_report_event(
        ev_type: str,
        *,
        state: str,
        status: str,
        model: str,
        account: str,
        family: str,
        reason: Optional[str] = None,
        exit_code: Optional[int] = None,
        rel_report_path: Optional[str] = None,
        commit_sha: Optional[str] = None,
        usage: Optional[Dict[str, Any]] = None,
        rules_digest: Optional[str] = None,
        local_load_delta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ev: Dict[str, Any] = {
            "type": ev_type, "node": execution.node_id, "graph": execution.task_id, "feature": execution.task_id,
            "node_type": execution.node_type, "placement": execution.lane, "agent": execution.agent, "model": model,
            "effort": execution.effort, "account": account, "family": family, "attempt": execution.attempt_id,
            "timestamp": ts, "state": state, "status": status, "sample_ref": execution.dispatch_id,
        }
        optional = (
            ("launch_model", execution.launch_model), ("repo", execution.target_repo_key), ("sha", execution.base_sha),
            ("commit", commit_sha), ("fence", execution.fence), ("branch", execution.branch), ("reason", reason),
            ("exit_code", exit_code), ("report_path", rel_report_path), ("usage", usage),
            ("rules_digest", rules_digest), ("local_load_delta", local_load_delta),
        )
        for key, val in optional:
            if val is not None:
                ev[key] = val
        return ev

    def _fail_unknown(reason: str) -> ExecutionResult:
        ledger.append(
            _build_report_event(
                "unknown_submitted",
                state="unknown_submitted",
                status="needs_you",
                model=execution.model or "",
                account=execution.account_handle or "",
                family=execution.family or "",
                reason=reason,
            )
        )
        return replace(
            execution,
            status="unknown_submitted",
            submitted=None,
            retryable=False,
            slot_kept=True,
            reason=reason,
            receipt=None,
        )

    if not isinstance(report, Mapping):
        return _fail_unknown("worker_report_missing")
    if report.get("timeout") is True or report.get("lost_reply") is True:
        return _fail_unknown("worker_report_timeout_or_lost")

    rep_did = report.get("dispatch_id")
    if not _is_valid_dispatch_id(rep_did) or rep_did != execution.dispatch_id:
        return _fail_unknown("worker_report_dispatch_id_mismatch")

    if "node_id" in report and report["node_id"] != execution.node_id:
        return _fail_unknown("worker_report_identity_mismatch")
    if "task_id" in report and report["task_id"] != execution.task_id:
        return _fail_unknown("worker_report_identity_mismatch")
    if "attempt_id" in report and (not _is_strict_int(report["attempt_id"]) or report["attempt_id"] != execution.attempt_id):
        return _fail_unknown("worker_report_identity_mismatch")

    exit_code = report.get("exit_code")
    if not _is_strict_int(exit_code):
        return _fail_unknown("worker_report_missing_exit_code")

    actual_family = execution.family
    if report.get("family") is not None:
        rfam = report["family"]
        if not _is_canonical_str(rfam) or rfam not in VALID_FAMILIES:
            return _fail_unknown("worker_report_invalid_family")
        actual_family = rfam

    actual_model = execution.model
    if report.get("served_model") is not None:
        rmod = report["served_model"]
        if not _is_canonical_str(rmod) or _contains_sensitive_ledger_value(rmod):
            return _fail_unknown("worker_report_invalid_model")
        actual_model = rmod

    actual_account = execution.account_handle
    if report.get("account_handle") is not None:
        racct = report["account_handle"]
        if not _is_canonical_str(racct) or not _HANDLE_RE.match(racct) or _contains_sensitive_ledger_value(racct):
            return _fail_unknown("worker_report_invalid_account")
        actual_account = racct

    resolved_wt = execution.worktree_path
    if resolved_wt is None and execution.node_type == "review" and sub_ev is not None:
        resolved_wt = _resolve_worktree_handle(ledger.state_dir, sub_ev.get("worktree_handle"))
    src_report_path: Any = report_path if report_path is not None else report.get("reportPath")
    rel_report_path: Optional[str] = None
    if src_report_path is not None:
        try:
            rel_report_path = _copy_report_artifact_to_state_dir(
                src_report_path,
                state_dir=ledger.state_dir,
                task_id=execution.task_id,
                node_id=execution.node_id,
                attempt_id=execution.attempt_id,
                worktree_path=resolved_wt,
                allow_verdict_location=(execution.node_type == "review"),
            )
        except ExecLocalError as exc:
            return replace(
                execution,
                status="rejected",
                submitted=True,
                retryable=False,
                slot_kept=True,
                reason=exc.code,
            )

    orca_cmd, git_cmd, repos_map = _resolve_cmds_for_report(exec_config, config_dir)
    active_runner = runner or default_runner
    outcome_status = "completed" if exit_code == 0 else "failed"
    writer_tip_sha: Optional[str] = None
    failure_reason: Optional[str] = None
    if outcome_status == "completed" and execution.node_type == "implement" and _worktree_has_git_entry(execution.worktree_path):
        assert execution.worktree_path is not None
        registered_repo = repos_map.get(execution.target_repo_key) if execution.target_repo_key else None
        writer_tip_sha, tip_err_code, _tip_err_detail = extract_and_verify_worktree_tip(
            execution.worktree_path,
            state_dir=ledger.state_dir,
            main_repo_path=registered_repo,
            expected_worktree_path=execution.worktree_path,
            runner=_adapt_accept_runner(runner),
            git_cmd=git_cmd,
        )
        if tip_err_code is not None:
            return replace(
                execution,
                status="rejected",
                submitted=True,
                retryable=False,
                slot_kept=True,
                reason=tip_err_code,
            )
        base_sha = next(
            (s.lower() for s in (execution.base_sha, sub_ev.get("sha") if sub_ev else None) if isinstance(s, str) and _HEX40_RE.match(s.lower())),
            None,
        )
        if writer_tip_sha is not None and writer_tip_sha.lower() == base_sha:
            # The commit lands on the branch before the receipt append, so a stop in between is collected again as committed work.
            writer_tip_sha, failure_reason = _settle_uncommitted_changes(
                execution, base_sha, state_dir=ledger.state_dir, runner=active_runner, git_cmd=git_cmd,
            )
            if failure_reason is not None:
                outcome_status, exit_code = "failed", 1
    receipt_usage = _build_usage(report.get("usage"), duration_s=_compute_duration_s(sub_ev.get("timestamp") if sub_ev else None, ts), default_source="worker_report")
    raw_rules_digest = execution.rules_digest or (sub_ev.get("rules_digest") if sub_ev else None)
    eff_rules_digest = raw_rules_digest if (isinstance(raw_rules_digest, str) and _HEX64_RE.match(raw_rules_digest)) else None
    load_delta = load_telemetry.delta_from_before(sub_ev.get("local_load_before") if sub_ev else None)
    receipt_event = _build_report_event(
            "receipt",
            state=outcome_status,
            status=outcome_status,
            model=actual_model,
            account=actual_account,
            family=actual_family,
            reason=failure_reason,
            exit_code=exit_code,
            rel_report_path=rel_report_path,
            commit_sha=writer_tip_sha,
            usage=receipt_usage,
            rules_digest=eff_rules_digest,
            local_load_delta=load_delta,
    )
    if outcome_status == "completed":
        ledger.append(receipt_event)

    # Release the Orca worker after reporting (both completed and failed); on any release failure
    # (nonzero, timeout, error, or unconfirmed JSON state) invoke worker-stop then retry release.
    # If stop fails or release is still not confirmed after stop, append unknown_submitted so the
    # node stays occupied and is never re-dispatched.
    cleanup_t0 = time.monotonic()
    release_argv = [*orca_probe.build_worker_release_argv(orca_cmd, execution.dispatch_id), "--json"]
    cleanup_interrupt: Optional[BaseException] = None
    try:
        release_rc, rel_err = _invoke_worker_release(active_runner, release_argv, execution.dispatch_id)
    except BaseException as exc:
        release_rc, rel_err, cleanup_interrupt = None, "interrupted", exc
    if rel_err is None:
        release_status = "released"
        release_reason: Optional[str] = None
    elif cleanup_interrupt is not None:
        release_status = "release_failed"
        release_reason = "worker_release_interrupted"
    else:
        stop_argv = [orca_cmd, "orchestration", "worker-stop", "--dispatch", execution.dispatch_id]
        try:
            stop_rc, stop_err = _invoke_cleanup_cmd(active_runner, stop_argv)
        except BaseException as exc:
            stop_rc, stop_err, cleanup_interrupt = None, "interrupted", exc
        if stop_err is None:
            try:
                retry_rc, retry_err = _invoke_worker_release(active_runner, release_argv, execution.dispatch_id)
            except BaseException as exc:
                retry_rc, retry_err, cleanup_interrupt = None, "interrupted", exc
            release_rc = retry_rc
            if cleanup_interrupt is not None:
                release_status = "release_failed"
                release_reason = f"worker_release_interrupted_after_stop_first_{rel_err}"
            elif retry_err is None:
                release_status = "stopped_and_released"
                release_reason = "worker_stopped_then_released"
            else:
                release_status = "release_failed"
                release_reason = f"worker_release_{retry_err}_after_stop"
                if (retry_err in _CLEANUP_CMD_ERRORS or retry_err.startswith("dispatch_mismatch")) and rel_err not in _CLEANUP_CMD_ERRORS:
                    release_reason += f"_first_{rel_err}"
        else:
            release_rc = stop_rc
            release_status = "release_failed"
            release_reason = (
                f"worker_stop_{stop_err}"
                if rel_err in _CLEANUP_CMD_ERRORS
                else f"worker_stop_{stop_err}_after_{rel_err}"
            )

    cleanup_event = _build_report_event(
            "worker_release",
            state=release_status,
            status=release_status,
            model=actual_model,
            account=actual_account,
            family=actual_family,
            reason=release_reason,
            exit_code=release_rc,
    )
    following = [cleanup_event]
    if release_status == "release_failed":
        following.append(
            _build_report_event(
                "unknown_submitted",
                state="unknown_submitted",
                status="unknown_submitted",
                model=actual_model,
                account=actual_account,
                family=actual_family,
                reason=release_reason,
                exit_code=release_rc,
            )
        )
    if outcome_status == "failed":
        ledger.append_terminal_receipt(receipt_event, release_reason=(failure_reason or "failed") if release_status != "release_failed" else None, following=following)
    else:
        ledger.append_many(following)
    if cleanup_interrupt is not None:
        raise cleanup_interrupt

    cleanup_elapsed = max(0.0, time.monotonic() - cleanup_t0)
    if sub_ev is None and execution.agent == "codex" and execution.fence is not None:
        # A late report may supply the dispatch ID for the first time. Reuse the CLI's
        # timeout binding against the snapshot taken before this report settled the worker.
        from . import dispatch, exec_local

        state = dispatch.replay_ledger_nodes(ledger_events).get(execution.node_id)
        if state and (state["attempt"], state["fence"]) == (execution.attempt_id, execution.fence):
            timed_out = exec_local.timed_out_worker_start(ledger_events, execution.node_id, execution.task_id, state)
            if timed_out is not None and timed_out[0].get("sample_ref") is None:
                sub_ev = timed_out[0]
    gateway_usage.record_seat_usage(
        ledger,
        node_id=execution.node_id,
        attempt=execution.attempt_id,
        fence=execution.fence,
        agent=execution.agent,
        lane=(sub_ev.get("lane") if isinstance(sub_ev, Mapping) and sub_ev.get("lane") else execution.lane),
        model=(sub_ev.get("model") if isinstance(sub_ev, Mapping) and sub_ev.get("model") else execution.model),
        launch_model=(sub_ev.get("launch_model") if isinstance(sub_ev, Mapping) and sub_ev.get("launch_model") else execution.launch_model),
        submit_ts=sub_ev.get("timestamp") if isinstance(sub_ev, Mapping) else None,
        receipt_ts=ts,
        query_ts=max(time.time(), ts + cleanup_elapsed),
        config_dir=config_dir,
        runner=gateway_runner,
    )

    resolved_verdict = (
        os.path.join(ledger.state_dir, rel_report_path)
        if (rel_report_path is not None and execution.node_type == "review")
        else execution.verdict_file
    )
    return replace(
        execution,
        status=outcome_status,
        submitted=True,
        retryable=False,
        slot_kept=(release_status == "release_failed"),
        worktree_path=resolved_wt,
        model=actual_model,
        account_handle=actual_account,
        family=actual_family,
        exit_code=exit_code,
        report_path=rel_report_path,
        verdict_file=resolved_verdict,
        release_status=release_status,
        reason=failure_reason,
        rules_digest=eff_rules_digest,
    )

__all__ = [n for n in globals() if not n.startswith("__")]
