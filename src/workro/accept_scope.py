"""Worktree intake, review evidence, and pinned verify commands."""
from __future__ import annotations

import concurrent.futures

from .accept_core import *
from .accept_paths import *
from .accept_policy import *
from .accept_store import *
from .accept_fs import *

def _run_checked(runner, argv, *, cwd=None, env=None, timeout=None):
    """Return (ok_result, raw_result, error). ok_result is set only when returncode is 0."""
    res, err = _invoke_runner(runner, argv, cwd=cwd, env=env, timeout=timeout)
    return (res if err is None and res is not None and res.returncode == 0 else None), res, err

def _run_detail(runner, argv, *, env=None, cwd=None, timeout=None, fallback="", use_stderr=True):
    """Return (ok_result, raw_result, detail). detail is set only when the command did not succeed."""
    ok, res, err = _run_checked(runner, argv, cwd=cwd, env=env, timeout=timeout)
    if ok is not None:
        return ok, res, None
    detail = err if err else (res.stderr.strip() if use_stderr and res is not None else fallback)
    return None, res, _redact_error_text(detail) if isinstance(detail, str) else detail

def _purge_roots(roots):
    for root in roots:
        shutil.rmtree(root, ignore_errors=True)

def _not_str_sequence(value: Any) -> bool:
    return isinstance(value, (str, bytes)) or not isinstance(value, Sequence)

def _refused_tree_entry(mode: str, kind: str, path: str) -> Optional[Tuple[str, str]]:
    """Return (reason, detail) when no commit may hold this tree entry, else None."""
    if mode == GIT_SYMLINK_MODE:
        return "symlink_rejected", f"tip tree contains symlink: {path!r}"
    if kind != "blob" or mode not in ALLOWED_TREE_BLOB_MODES:
        return "non_regular_file_rejected", f"tip tree contains non-regular entry {mode}/{kind}: {path!r}"
    return None

def stop_on_refused_base(git_cmd: str, repo_path: Union[str, Path], base_sha: str, owned_files: Sequence[str]) -> None:
    """Stop for a person when the base holds an entry that acceptance refuses and this order may not change."""
    argv = [git_cmd, "-C", str(repo_path), "ls-tree", "-r", "-z", "--full-tree", base_sha]
    # Local replacement refs are absent from the clean checkout used for acceptance.
    env = dict(_clean_git_env(), GIT_NO_REPLACE_OBJECTS="1")
    listed, _, _ = _run_checked(default_runner, argv, env=env, timeout=15)
    # Without a readable answer nothing stops here: acceptance looks at every commit again.
    tree = _parse_git_ls_tree_z(listed.stdout)[0] if listed is not None else {}
    found = [(path, mode, kind, refused[0]) for path, (mode, kind, _sha) in tree.items()
             if (refused := _refused_tree_entry(mode, kind, path)) and not path_within_owned_files(path, owned_files)]
    if found:
        path, mode, kind, reason = found[0]
        more = f" and {len(found) - 1} more" if len(found) > 1 else ""
        raise ReviewNeedsHuman(f"remove {path!r} from the base branch, then send the order again: base {base_sha[:12]} holds it as "
                               f"{mode}/{kind}, and no commit with such an entry is accepted ({reason}){more}")

def _inspect_worktree_impl(
    worker_path: Union[str, Path], base_sha: str, owned_files: Sequence[str], *,
    main_repo_path: Optional[Union[str, Path]] = None, expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False, verdict_file: Optional[str] = None, expected_tip: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None, runner: Optional[RunnerFn] = None, snapshot_roots: List[str],
) -> Tuple[IntakeResult, Optional[ValidatedWorktreeGit], Optional[Path], Optional[str], Optional[str]]:
    """Zero-trust inspection using pure-Python worktree validation + engine-owned clean repo (zero git in untrusted dirs)."""
    if not isinstance(worker_path, (str, Path)) or not str(worker_path).strip():
        return IntakeResult(ok=False, reason="invalid_worker_path", detail="worker_path must be non-empty", readonly=readonly), None, None, None, None

    norm_base = _normalize_git_sha(base_sha)
    if norm_base is None:
        return IntakeResult(ok=False, reason="invalid_base_sha", detail="base_sha must be a 40- or 64-hex commit SHA", readonly=readonly), None, None, None, None

    wt_git: Optional[ValidatedWorktreeGit] = None

    def _fail(reason: str, detail: str, *, tip=None, changed=(), vf=None, violations=()):
        result = IntakeResult(
            ok=False, reason=reason, detail=detail, base_sha=norm_base, readonly=readonly,
            tip_sha=tip, changed_files=changed, verdict_file=vf, violations=violations,
        )
        return result, wt_git, None, None, None

    norm_expected_tip: Optional[str] = None
    if expected_tip is not None:
        norm_expected_tip = _normalize_git_sha(expected_tip)
        if norm_expected_tip is None:
            return _fail("invalid_tip", "expected_tip must be a valid commit SHA")

    if _not_str_sequence(owned_files):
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
    repo_args = ["git", "-C", str(clean_repo_dir)]
    quoted = ("-c", "core.quotepath=off")
    # (argv, fallback, parser, fail_reason, use_stderr). Ancestor has no stdout parser.
    git_steps = (
        ([*repo_args, "merge-base", "--is-ancestor", norm_base, tip_sha], f"base {norm_base} is not an ancestor of tip {tip_sha}", None, "base_not_ancestor", False),
        ([*repo_args, *quoted, "diff", "--raw", "-z", "--no-renames", norm_base, tip_sha], "git diff --raw failed", _parse_git_diff_raw_z, "git_error", True),
        ([*repo_args, *quoted, "ls-tree", "-r", "-z", tip_sha], "git ls-tree failed", _parse_git_ls_tree_z, "git_error", True),
    )
    git_out = []
    for argv, fallback, parser, reason, use_stderr in git_steps:
        ok, _, detail = _run_detail(runner, argv, env=git_env, fallback=fallback, use_stderr=use_stderr)
        if ok is None:
            return _fail(reason, detail, tip=tip_sha)
        if parser is None:
            git_out.append(ok)
            continue
        parsed, err = parser(ok.stdout)
        if err is not None:
            return _fail("git_error", err, tip=tip_sha)
        git_out.append(parsed)
    _ancestor, committed_rows, tip_tree = git_out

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
            clean_repo_dir, tip_sha, base_sha=None, runner=runner, snapshot_roots=snapshot_roots
        )
        if snap_tmp_root is not None:
            snapshot_roots.append(snap_tmp_root)
        if snap_err is not None or snap_tmp_root is None or snap_dir is None or snap_home is None:
            return _fail((snap_err.reason if snap_err is not None else None) or "checkout_failed", (snap_err.detail if snap_err is not None else None) or "failed to create fresh snapshot from engine clean repo")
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
        refused = _refused_tree_entry(t_mode, t_type, tree_path)
        if refused is not None:
            return _fail(*refused, tip=tip_sha)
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
    worker_path: Union[str, Path], base_sha: str, owned_files: Sequence[str], *,
    main_repo_path: Optional[Union[str, Path]] = None, expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False, verdict_file: Optional[str] = None, expected_tip: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None, runner: Optional[RunnerFn] = None,
) -> IntakeResult:
    """Zero-trust inspection of a worker's isolated worktree (Plan §8.4)."""
    snapshot_roots: List[str] = []
    try:
        return _inspect_worktree_impl(
            worker_path, base_sha, owned_files, main_repo_path=main_repo_path,
            expected_worktree_path=expected_worktree_path, readonly=readonly, verdict_file=verdict_file,
            expected_tip=expected_tip, state_dir=state_dir, runner=runner, snapshot_roots=snapshot_roots,
        )[0]
    finally:
        _purge_roots(snapshot_roots)

def extract_diff_changed_lines(diff_text: str) -> List[str]:
    if not isinstance(diff_text, str) or not diff_text:
        return []
    in_hunk, changed = False, []
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            in_hunk = False
        elif raw_line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and not raw_line.startswith(("+++ ", "--- ", "\\ No newline")) and raw_line[:1] in "+-" and raw_line[1:].strip():
            changed.append(raw_line[1:])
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
    if exe == "sed":
        # Allow strictly `sed -n <start>[,<end>]p <file>` (no -e/-f/substitution synthesis).
        return len(tokens) == 4 and tokens[1] == "-n" and bool(_SAFE_SED_RANGE_RE.match(tokens[2])) and not tokens[3].startswith("-")
    if exe != "git":
        return exe in ALLOWED_READ_EXECUTABLES
    i, subcmd = 1, None
    while i < len(tokens) and subcmd is None:
        tok = tokens[i]
        if tok in ("-C", "-c", "--git-dir", "--work-tree") and i + 1 < len(tokens):
            i += 2
        elif tok.startswith("-"):
            i += 1
        else:
            subcmd, i = tok, i + 1
    if subcmd not in ALLOWED_GIT_READ_SUBCOMMANDS:
        return False
    return all(flag.split("=", 1)[0] not in _FORBIDDEN_GIT_READ_FLAGS for flag in tokens[i:])

def _diff_body_candidates(text: str) -> List[str]:
    bodies = [text]
    if text.startswith(("+", "-")) and not text.startswith(("+++ ", "--- ")):
        bodies.append(text[1:])
    return bodies

def _extract_exact_line_candidates(out_line: str) -> Tuple[str, ...]:
    cands = _diff_body_candidates(out_line)
    for pattern in (_LINE_NUM_TAB_RE, _GREP_LINE_PREFIX_RE):
        match = pattern.match(out_line)
        if match:
            cands.extend(_diff_body_candidates(match.group(1)))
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
        if not _is_strict_int(entry["exit_code"]) or entry["exit_code"] != 0 or not _command_is_allowed_read(entry["command"]) or not entry["stdout"]:
            continue
        for out_line in entry["stdout"].splitlines():
            for cand in _extract_exact_line_candidates(out_line):
                if cand in changed_set:
                    return cand
    return None

def _review_result(ok: bool, **fields: Any) -> ReviewEvidenceResult:
    return ReviewEvidenceResult(ok=ok, **fields)

def verify_review_evidence(
    verdict: Mapping[str, Any], *, audit_record: Mapping[str, Any], repo_path: Union[str, Path],
    expected_repo: str, expected_base: str, expected_tip: Optional[str] = None, writer_family: Optional[str] = None,
    excluded_families: Optional[Sequence[str]] = None, require_writer_family: bool = True,
    runner: Optional[RunnerFn] = None, _use_pinned_tip: bool = False,
) -> ReviewEvidenceResult:
    """Verify strict 5-key verdict paired with Workro's strict trusted audit_record."""
    if not isinstance(repo_path, (str, Path)) or not str(repo_path).strip():
        return _review_result(False, reason="invalid_worker_path", detail="repo_path must be a non-empty path")
    if not _is_valid_repo_name(expected_repo):
        return _review_result(False, reason="invalid_repo", detail="expected_repo must be canonical owner/name")
    norm_expected_repo, norm_expected_base = expected_repo.strip(), _normalize_git_sha(expected_base)
    if norm_expected_base is None:
        return _review_result(False, reason="invalid_base_sha", detail="expected_base must be a valid commit SHA")

    def _fail(reason: str, detail: str, *, stale: bool = False, tip=None, diff=None, node=None, sess=None, fam=None, model=None) -> ReviewEvidenceResult:
        return _review_result(False, reason=reason, detail=detail, stale=stale, repo=norm_expected_repo, base_sha=norm_expected_base, tip_sha=tip, diff_sha256=diff, review_node=node, session=sess, served_family=fam, served_model=model)

    clean_v, v_reason, v_detail = _validate_strict_verdict(verdict)
    if v_reason is not None or clean_v is None:
        return _fail(v_reason or "invalid_verdict_schema", v_detail or "invalid verdict schema")
    clean_audit, a_reason, a_detail = _validate_strict_audit_record(audit_record)
    if a_reason is not None or clean_audit is None:
        return _fail(a_reason or "invalid_audit_record", a_detail or "invalid audit_record")
    rev_node, sess = clean_audit["node"], clean_audit["session"]
    if clean_v["repo"] != norm_expected_repo or clean_audit["repo"] != norm_expected_repo:
        return _fail("repo_mismatch", "verdict or audit_record repo does not match expected_repo", node=rev_node, sess=sess)
    if clean_v["base"] != norm_expected_base or clean_audit["base"] != norm_expected_base:
        return _fail("base_mismatch", "verdict or audit_record base does not match expected_base", node=rev_node, sess=sess)
    if clean_v["verdict"].lower() not in PASSING_VERDICTS:
        return _fail("review_verdict_rejected", f"review verdict is not passing: {clean_v['verdict']!r}", tip=clean_v["tip"], node=rev_node, sess=sess)
    if _use_pinned_tip and expected_tip is not None:
        actual_tip = _normalize_git_sha(expected_tip)
        if actual_tip is None:
            return _fail("stale_tip", "invalid expected_tip", stale=True, node=rev_node, sess=sess)
    else:
        actual_tip, tip_err = _read_head_commit(repo_path, runner)
        if tip_err is not None or actual_tip is None:
            return _fail("invalid_tip", tip_err or "failed to resolve current repo tip", node=rev_node, sess=sess)
        norm_expected_tip = _normalize_git_sha(expected_tip) if expected_tip is not None else actual_tip
        if norm_expected_tip is None or norm_expected_tip != actual_tip:
            return _fail("stale_tip", "repo HEAD moved away from expected_tip", stale=True, tip=actual_tip, node=rev_node, sess=sess)
    if clean_v["tip"] != actual_tip or clean_audit["tip"] != actual_tip:
        return _fail("stale_tip", "verdict or audit_record tip is stale relative to current HEAD", stale=True, tip=actual_tip, node=rev_node, sess=sess)
    actual_diff_sha, diff_text, diff_err = compute_diff_sha256(repo_path, norm_expected_base, actual_tip, runner=runner)
    if diff_err is not None or actual_diff_sha is None or diff_text is None:
        return _fail(diff_err or "diff_compute_failed", "unable to recompute diff_sha256", tip=actual_tip, node=rev_node, sess=sess)

    def _bound(reason: str, detail: str, *, stale: bool = False, fam=None, model=None) -> ReviewEvidenceResult:
        return _fail(reason, detail, stale=stale, tip=actual_tip, diff=actual_diff_sha, node=rev_node, sess=sess, fam=fam, model=model)

    if clean_v["diff_sha256"] != actual_diff_sha or clean_audit["diff_sha256"] != actual_diff_sha:
        return _bound("diff_hash_mismatch", "verdict or audit_record diff_sha256 mismatches recomputed diff", stale=True)
    matched_line = _find_read_evidence_match(extract_diff_changed_lines(diff_text), clean_audit["commands"])
    if matched_line is None:
        return _bound("missing_read_evidence", "no whole changed diff line matched in trusted audit read command output")
    served_family, served_clean, id_reason, id_detail = _validate_strict_model_identity(clean_audit["model_identity"])
    if id_reason is not None or served_family is None or served_clean is None:
        return _bound(id_reason or "invalid_model_identity", id_detail or "invalid model_identity", fam=served_family, model=served_clean)
    disallowed: Set[str] = set()
    if require_writer_family or writer_family is not None:
        norm_writer_fam = normalize_family(writer_family)
        if norm_writer_fam is None:
            return _bound("unknown_writer_family", "writer family must be known and valid before accepting review", fam=served_family, model=served_clean)
        disallowed.add(norm_writer_fam)
    if excluded_families is not None:
        if _not_str_sequence(excluded_families):
            return _bound("invalid_excluded_families", "excluded_families must be a sequence of family names")
        for fam in excluded_families:
            nf = normalize_family(fam)
            if nf is None:
                return _bound("invalid_excluded_families", f"invalid family in excluded_families: {fam!r}")
            disallowed.add(nf)
    if served_family in disallowed:
        return _bound("same_family_reviewer", f"reviewer family {served_family!r} is disallowed", fam=served_family, model=served_clean)
    return _review_result(True, repo=norm_expected_repo, base_sha=norm_expected_base, tip_sha=actual_tip, diff_sha256=actual_diff_sha, review_node=rev_node, session=sess, served_family=served_family, served_model=served_clean, matched_line=matched_line)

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
    while idx < len(tokens) and (m := _ENV_ASSIGN_RE.match(tokens[idx])):
        env_overrides[m.group(1)] = m.group(2)
        idx += 1
    argv = tokens[idx:]
    if not argv:
        return None, {}, "verify command missing executable after env assignments"
    return argv, env_overrides, None

_ParsedVerifyCmd = Tuple[List[str], Dict[str, str], str]
_ParsedVerifyPlan = Union[List[_ParsedVerifyCmd], List[List[_ParsedVerifyCmd]]]

def _parse_command_sequence(
    raw_cmds: Sequence[Any],
) -> Tuple[Optional[List[_ParsedVerifyCmd]], Optional[str]]:
    parsed: List[_ParsedVerifyCmd] = []
    for raw_cmd in raw_cmds:
        argv, env_ov, err = _parse_policy_command(raw_cmd)
        if err is not None or argv is None:
            return None, err
        display = raw_cmd.strip() if isinstance(raw_cmd, str) else shlex.join(argv)
        parsed.append((argv, env_ov, display))
    return parsed, None

def _is_parsed_verify_command(item: Any) -> bool:
    return (
        isinstance(item, tuple)
        and len(item) == 3
        and isinstance(item[0], list)
        and isinstance(item[1], dict)
        and isinstance(item[2], str)
    )

def _select_verify_policy_entry(
    repo_policy: Mapping[str, Any],
    expected_repo: Optional[str],
    *,
    allow_missing_repo: bool = False,
) -> Tuple[Optional[Mapping[str, Any]], Optional[str], Optional[str]]:
    repos = repo_policy.get("repos")
    has_top_verify = "verify_commands" in repo_policy or "verify_groups" in repo_policy
    if isinstance(repos, Mapping):
        if expected_repo is not None and expected_repo in repos:
            sub = repos[expected_repo]
            if not isinstance(sub, Mapping):
                return None, "missing_repo_policy", "malformed repo entry in trusted repo_policy"
            if "verify_commands" in sub or "verify_groups" in sub or not has_top_verify:
                return sub, None, None
        elif not has_top_verify:
            if allow_missing_repo:
                return None, None, None
            return None, "missing_repo_policy", "repo not found in trusted repo_policy"
    return repo_policy, None, None

def _extract_verify_timeout_s(
    repo_policy: Any,
    expected_repo: Optional[str] = None,
) -> Tuple[float, Optional[str], Optional[str]]:
    """Extract and validate optional verify_timeout_s from a repo policy entry; absent means 300s."""
    if not isinstance(repo_policy, Mapping):
        return DEFAULT_VERIFY_TIMEOUT_S, None, None
    entry, sel_err, sel_detail = _select_verify_policy_entry(repo_policy, expected_repo, allow_missing_repo=True)
    if sel_err is not None:
        return DEFAULT_VERIFY_TIMEOUT_S, sel_err, sel_detail
    if entry is None:
        return DEFAULT_VERIFY_TIMEOUT_S, None, None

    policy_repo = entry.get("repo")
    if expected_repo is not None and policy_repo is not None:
        if not isinstance(policy_repo, str) or policy_repo.strip() != expected_repo.strip():
            return DEFAULT_VERIFY_TIMEOUT_S, "policy_repo_mismatch", f"repo_policy targets {policy_repo!r}, not {expected_repo!r}"

    if "verify_timeout_s" not in entry:
        return DEFAULT_VERIFY_TIMEOUT_S, None, None
    timeout_s, err = validate_verify_timeout_s(entry["verify_timeout_s"])
    if err is not None or timeout_s is None:
        return DEFAULT_VERIFY_TIMEOUT_S, "invalid_verify_timeout", err
    return timeout_s, None, None

_INVALID_HIGH_RISK_PATHS_DETAIL = (
    "repos and the repository entry must be objects, and high_risk_paths must be a list of non-empty strings"
)

def _extract_trusted_verify_commands(
    repo_policy: Any,
    expected_repo: Optional[str] = None,
) -> Tuple[Optional[_ParsedVerifyPlan], Optional[str], Optional[str]]:
    plan, reason, detail = _parse_trusted_verify_commands(repo_policy, expected_repo)
    if reason and expected_repo is not None:
        # A malformed repository mapping can also hide the commands during CLI preflight.
        path_reason, _ = high_risk_path_refusal(repo_policy, expected_repo, ())
        if path_reason:
            return None, path_reason, _INVALID_HIGH_RISK_PATHS_DETAIL
    return plan, reason, detail

def _parse_trusted_verify_commands(
    repo_policy: Any,
    expected_repo: Optional[str] = None,
) -> Tuple[Optional[_ParsedVerifyPlan], Optional[str], Optional[str]]:
    if not isinstance(repo_policy, Mapping):
        return None, "missing_repo_policy", "trusted repo_policy mapping is required"

    entry, sel_err, sel_detail = _select_verify_policy_entry(repo_policy, expected_repo)
    if sel_err is not None or entry is None:
        return None, sel_err, sel_detail

    policy_repo = entry.get("repo")
    if expected_repo is not None and policy_repo is not None:
        if not isinstance(policy_repo, str) or policy_repo.strip() != expected_repo.strip():
            return None, "policy_repo_mismatch", f"repo_policy targets {policy_repo!r}, not {expected_repo!r}"

    if "verify_timeout_s" in entry:
        _, to_err = validate_verify_timeout_s(entry["verify_timeout_s"])
        if to_err is not None:
            return None, "invalid_verify_timeout", to_err

    raw_groups = entry.get("verify_groups")
    if raw_groups is not None:
        if _not_str_sequence(raw_groups):
            return None, "invalid_verify_command", "verify_groups must be a non-empty sequence of command sequences"
        if len(raw_groups) == 0:
            return None, "missing_verify_commands", "trusted repo_policy must declare non-empty verify_groups"
        parsed_groups: List[List[_ParsedVerifyCmd]] = []
        for raw_group in raw_groups:
            if _not_str_sequence(raw_group) or len(raw_group) == 0:
                return None, "invalid_verify_command", "each verify_groups entry must be a non-empty command sequence"
            parsed_group, err = _parse_command_sequence(raw_group)
            if err is not None or parsed_group is None:
                return None, "invalid_verify_command", err
            parsed_groups.append(parsed_group)
        return parsed_groups, None, None

    raw_cmds = entry.get("verify_commands")
    if not isinstance(raw_cmds, Sequence) or isinstance(raw_cmds, (str, bytes)) or len(raw_cmds) == 0:
        return None, "missing_verify_commands", "trusted repo_policy must declare non-empty verify_commands"

    parsed, err = _parse_command_sequence(raw_cmds)
    if err is not None or parsed is None:
        return None, "invalid_verify_command", err
    return parsed, None, None

def high_risk_path_refusal(accept_policy: Any, repo: str, changed: Sequence[str]) -> Tuple[Optional[str], Optional[str]]:
    """Compare the changed paths of a writer below tier high with the listed high-risk paths of ``repo``.

    Returns (reason, listed path), or (None, None) when nothing conflicts. The list is read as at the split.
    """
    repos = accept_policy.get("repos", {}) if isinstance(accept_policy, Mapping) else {}
    entry = repos.get(repo, {}) if isinstance(repos, Mapping) else None
    listed = entry.get("high_risk_paths", []) if isinstance(entry, Mapping) else None
    if not isinstance(listed, list) or not all(isinstance(item, str) and item.strip() for item in listed):
        return "high_risk_paths_invalid", None
    if not listed or not changed:
        return None, None
    from .plan_check import paths_conflict

    hit = next((path for path in listed if any(paths_conflict(own, path) for own in changed)), None)
    return (None, None) if hit is None else ("high_risk_path_below_high", hit)

def _create_pinned_snapshot(
    clean_repo_path: Union[str, Path],
    tip_sha: str,
    *,
    base_sha: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S,
    snapshot_roots: Optional[List[str]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[VerifyResult]]:
    """Create a fresh detached snapshot checkout strictly from an engine-owned clean repo."""
    tmp_root = os.path.realpath(tempfile.mkdtemp(prefix="workro-verify-"))
    if snapshot_roots is not None:
        snapshot_roots.append(tmp_root)  # The caller removes it also when a git call gives no answer.
    checkout_dir, clean_home = os.path.join(tmp_root, "checkout"), os.path.join(tmp_root, "home")
    os.makedirs(clean_home, exist_ok=True, mode=0o700)
    git_env = _clean_git_env(clean_home)

    def _snap_fail(reason: str, detail: str, cmd: str, rc: int = -1) -> Tuple[None, None, None, VerifyResult]:
        shutil.rmtree(tmp_root, ignore_errors=True)
        return None, None, None, VerifyResult(ok=False, reason=reason, detail=detail, red_class="infra_red", failed_command=cmd, exit_code=rc)

    def _git_step(argv, label, fallback, reason="checkout_failed", use_stderr=True):
        ok, res, detail = _run_detail(runner, argv, env=git_env, timeout=timeout_s, fallback=fallback, use_stderr=use_stderr)
        return (ok, None) if ok is not None else (None, _snap_fail(reason, detail, label, res.returncode if res is not None else -1))

    _clone, failed = _git_step(
        ["git", "-c", "protocol.ext.allow=never", "clone", "--no-hardlinks", "--no-checkout", "--template=", "--", str(clean_repo_path), checkout_dir],
        "git clone", "git clone failed",
    )
    if failed:
        return failed
    shutil.rmtree(os.path.join(checkout_dir, ".git", "hooks"), ignore_errors=True)
    _checkout, failed = _git_step(
        ["git", "-C", checkout_dir, "-c", "core.symlinks=false", "checkout", "--detach", tip_sha],
        "git checkout", "git checkout failed",
    )
    if failed:
        return failed

    head_ok, _head_res, head_err = _run_checked(
        runner, ["git", "-C", checkout_dir, "rev-parse", "--verify", "HEAD^{commit}"], env=git_env, timeout=timeout_s,
    )
    checked_tip = _normalize_git_sha(head_ok.stdout.strip()) if head_ok is not None else None
    if checked_tip != tip_sha:
        return _snap_fail("checkout_failed", head_err or f"clean checkout HEAD {checked_tip!r} != expected tip {tip_sha!r}", "git rev-parse", 1)

    if base_sha is not None:
        _ancestor, failed = _git_step(
            ["git", "-C", checkout_dir, "merge-base", "--is-ancestor", base_sha, tip_sha],
            "git merge-base", "base is not ancestor of tip in pinned snapshot", "base_not_ancestor", False,
        )
        if failed:
            return failed

    return tmp_root, checkout_dir, clean_home, None

def _run_verify_sequence(
    checkout_dir: str,
    clean_home: str,
    parsed_cmds: Sequence[_ParsedVerifyCmd],
    *,
    runner: Optional[RunnerFn],
    timeout_s: float,
) -> VerifyResult:
    ran: List[str] = []

    def _stop(
        reason: str,
        detail: str,
        rc: int,
        *,
        timed_out: bool = False,
        limit_s: Optional[float] = None,
        elapsed_s: Optional[float] = None,
    ) -> VerifyResult:
        return VerifyResult(
            ok=False,
            reason=reason,
            detail=detail,
            red_class=reason,
            failed_command=display,
            exit_code=rc,
            commands_run=tuple(ran),
            timed_out=timed_out,
            timeout_s=limit_s,
            elapsed_s=elapsed_s,
        )

    for argv, env_ov, display in parsed_cmds:
        ran.append(display)
        t0 = time.monotonic()
        ok, res, err = _run_checked(
            runner, argv, cwd=checkout_dir, env=_safe_verify_env(env_ov, clean_home), timeout=timeout_s,
        )
        if ok is not None:
            continue
        if err == _RUNNER_TIMEOUT_ERR:
            elapsed_s = round(max(0.0, time.monotonic() - t0), 3)
            limit_s = float(timeout_s)
            detail = f"verify command timed out after {elapsed_s:.3f}s (limit {limit_s:g}s): {display}"
            return _stop("infra_red", detail, -1, timed_out=True, limit_s=limit_s, elapsed_s=elapsed_s)
        if err is not None or res is None:
            red = classify_failure({"step": display, "exit_reason": err or "runner unavailable"})
            return _stop(red, _redact_error_text(err) if err else "verify command execution failed", -1)
        combined_err = "\n".join(part for part in (res.stderr.strip(), res.stdout.strip()) if part)
        red = classify_failure({"step": display, "exit_reason": combined_err or f"exit_code={res.returncode}"})
        if red not in VALID_RED_CLASSES:
            red = "test_red"
        return _stop(red, f"verify command exited {res.returncode}", res.returncode)
    return VerifyResult(ok=True, commands_run=tuple(ran))

def _execute_verify_commands_in_checkout(
    checkout_dir: str,
    clean_home: str,
    parsed_cmds: Union[Sequence[_ParsedVerifyCmd], Sequence[Sequence[_ParsedVerifyCmd]]],
    *,
    runner: Optional[RunnerFn],
    timeout_s: float,
) -> VerifyResult:
    if not parsed_cmds:
        return VerifyResult(ok=True, commands_run=())
    if _is_parsed_verify_command(parsed_cmds[0]):
        return _run_verify_sequence(checkout_dir, clean_home, parsed_cmds, runner=runner, timeout_s=timeout_s)  # type: ignore[arg-type]

    groups: List[Sequence[_ParsedVerifyCmd]] = list(parsed_cmds)  # type: ignore[arg-type]
    group_homes: List[str] = []
    try:
        try:
            os.makedirs(clean_home, exist_ok=True, mode=0o700)
            base_home = os.path.realpath(clean_home)
            for idx in range(len(groups)):
                group_homes.append(os.path.realpath(tempfile.mkdtemp(prefix=f"group-{idx}-", dir=base_home)))
        except OSError as exc:
            return VerifyResult(
                ok=False,
                reason="infra_red",
                detail=f"failed to prepare isolated group home: {exc}",
                red_class="infra_red",
                exit_code=-1,
            )

        def _run_group(idx: int) -> VerifyResult:
            return _run_verify_sequence(
                checkout_dir,
                group_homes[idx],
                groups[idx],
                runner=runner,
                timeout_s=timeout_s,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(len(groups), 32))) as pool:
            futures = [pool.submit(_run_group, idx) for idx in range(len(groups))]
            results = [fut.result() for fut in futures]

        all_ran = tuple(cmd for res in results for cmd in res.commands_run)
        for res in results:
            if not res.ok:
                return VerifyResult(
                    ok=False,
                    reason=res.reason,
                    detail=res.detail,
                    red_class=res.red_class,
                    failed_command=res.failed_command,
                    exit_code=res.exit_code,
                    commands_run=all_ran,
                    timed_out=res.timed_out,
                    timeout_s=res.timeout_s,
                    elapsed_s=res.elapsed_s,
                )
        return VerifyResult(ok=True, commands_run=all_ran)
    finally:
        _purge_roots(group_homes)

def run_verify_commands(
    source_repo_path: Union[str, Path],
    tip_sha: str,
    repo_policy: Mapping[str, Any],
    *,
    expected_repo: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    timeout_s: Optional[float] = None,
) -> VerifyResult:
    norm_tip = _normalize_git_sha(tip_sha)
    if norm_tip is None:
        return VerifyResult(ok=False, reason="invalid_tip", detail="tip_sha must be a valid commit SHA")
    parsed_cmds, pol_reason, pol_detail = _extract_trusted_verify_commands(repo_policy, expected_repo=expected_repo)
    if pol_reason is not None or parsed_cmds is None:
        return VerifyResult(ok=False, reason=pol_reason, detail=pol_detail)
    if timeout_s is not None:
        eff_timeout_s, to_detail = validate_verify_timeout_s(timeout_s)
        if to_detail is not None or eff_timeout_s is None:
            return VerifyResult(ok=False, reason="invalid_verify_timeout", detail=to_detail)
    else:
        eff_timeout_s, to_reason, to_detail = _extract_verify_timeout_s(repo_policy, expected_repo=expected_repo)
        if to_reason is not None:
            return VerifyResult(ok=False, reason=to_reason, detail=to_detail)
    clean_roots: List[str] = []
    try:
        clean_dir, _, fetch_err, fetch_detail = _ensure_and_fetch_clean_repo(
            Path(source_repo_path), state_dir=None, runner=runner, snapshot_roots=clean_roots,
            include_source_head=_source_head_is_resolvable(Path(source_repo_path)),
        )
        if fetch_err is not None or clean_dir is None:
            return VerifyResult(ok=False, reason="checkout_failed", detail=fetch_detail or "git fetch failed", red_class="infra_red", failed_command="git fetch", exit_code=-1)
        tmp_root, checkout_dir, clean_home, snap_err = _create_pinned_snapshot(clean_dir, norm_tip, runner=runner, timeout_s=DEFAULT_VERIFY_TIMEOUT_S)
        if tmp_root is not None:
            clean_roots.append(tmp_root)
        if snap_err is not None or checkout_dir is None or clean_home is None:
            return snap_err or VerifyResult(ok=False, reason="checkout_failed", detail="snapshot creation failed", red_class="infra_red")
        return _execute_verify_commands_in_checkout(checkout_dir, clean_home, parsed_cmds, runner=runner, timeout_s=eff_timeout_s)
    finally:
        _purge_roots(clean_roots)

__all__ = [name for name in globals() if not name.startswith("__")]
