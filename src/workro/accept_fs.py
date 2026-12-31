"""Worktree git resolution, clean-repo fetch, and diff hashing."""
from __future__ import annotations

from .accept_core import *
from .accept_paths import *
from .accept_policy import *

def _read_head_commit(
    repo_path: Union[str, Path],
    runner: Optional[RunnerFn],
    *,
    git_cmd: str = "git",
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve repo_path HEAD commit via an engine-owned clean bare repo (never runs git inside repo_path)."""
    roots: List[str] = []
    try:
        clean_dir, clean_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
            Path(repo_path),
            state_dir=None,
            runner=runner,
            snapshot_roots=roots,
            git_cmd=git_cmd,
            include_source_head=True,
        )
        if f_err is not None or clean_dir is None:
            return None, f_detail or "cannot fetch repo into clean repo"
        res, err = _invoke_runner(
            runner,
            [git_cmd, "-C", str(clean_dir), "rev-parse", "--verify", "refs/heads/src/HEAD^{commit}"],
            env=_clean_git_env(clean_home),
        )
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
    if err is not None or res is None or res.returncode != 0:
        return None, _redact_error_text(err or (res.stderr.strip() if res else "cannot resolve HEAD commit"))
    sha = _normalize_git_sha(res.stdout.strip())
    return (sha, None) if sha is not None else (None, "HEAD did not resolve to a valid commit SHA")

def _symlink_ancestors(
    path: Union[str, Path], *, base_dir: Optional[Union[str, Path]] = None
) -> Optional[Set[str]]:
    """Collect symlink components along path without collapsing sym/..; returns None if path is empty/NUL."""
    raw = str(path)
    if not raw or "\x00" in raw:
        return None
    syms: Set[str] = set()
    if os.path.isabs(raw):
        cur = os.path.sep
    else:
        anchor_src = base_dir if base_dir is not None else os.getcwd()
        base_syms = _symlink_ancestors(anchor_src)
        if base_syms is None:
            return None
        syms.update(base_syms)
        raw_base = str(anchor_src)
        cur = os.path.normpath(raw_base) if os.path.isabs(raw_base) else os.path.normpath(os.path.join(os.getcwd(), raw_base))
    for seg in (p for p in raw.split(os.path.sep) if p and p != "."):
        cur = os.path.dirname(cur) if seg == ".." else os.path.join(cur, seg)
        if os.path.islink(cur):
            syms.add(cur)
    return syms

def _has_symlink_component(path: Union[str, Path], *, base_dir: Optional[Union[str, Path]] = None) -> bool:
    """Return True if path is invalid or any component is a symlink without collapsing sym/.. first."""
    syms = _symlink_ancestors(path, base_dir=base_dir)
    return syms is None or bool(syms)

def _is_linked_worktree_dot_git(worker_dir: Union[str, Path]) -> bool:
    """Return True if worker_dir (or its symlink target) uses a linked worktree .git file."""
    try:
        w_st = os.lstat(worker_dir)
    except (OSError, ValueError):
        return False
    base = Path(os.path.realpath(str(worker_dir))) if stat.S_ISLNK(w_st.st_mode) else Path(worker_dir)
    try:
        dg_st = os.stat(base / ".git")
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(dg_st.st_mode)

def _read_regular_bytes_nofollow(
    path: Path,
    *,
    max_bytes: int = 4096,
    anchor_dir: Optional[Path] = None,
    reject_dir_symlinks: bool = True,
    require_single_link: bool = False,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Open and read a bounded regular file walking directories with O_NOFOLLOW|O_DIRECTORY.

    Returns (data, None) on success or (None, err_code) where err_code is one of:
    'symlink', 'not_regular', 'hardlink', 'too_large', 'unreadable'.
    """
    raw_path = str(path)
    if not raw_path or "\x00" in raw_path:
        return None, "unreadable"
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    dfd = -1
    try:
        if anchor_dir is not None:
            rel = os.path.relpath(os.path.normpath(raw_path), os.path.normpath(str(anchor_dir)))
            if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
                return None, "unreadable"
            walk = [p for p in os.path.realpath(str(anchor_dir)).split(os.sep) if p] + [
                p for p in rel.split(os.sep) if p and p != "."
            ]
        elif reject_dir_symlinks:
            abs_p = os.path.normpath(raw_path if os.path.isabs(raw_path) else os.path.join(os.getcwd(), raw_path))
            walk = [p for p in abs_p.split(os.sep) if p and p != "."]
        else:
            walk = []
            try:
                fd = os.open(raw_path, leaf_flags)
            except OSError as exc:
                return None, ("symlink" if exc.errno == errno.ELOOP else "unreadable")
        if walk:
            dfd = os.open(os.sep, dir_flags)
            for seg in walk[:-1]:
                try:
                    nxt = os.open(seg, dir_flags, dir_fd=dfd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        try:
                            if stat.S_ISLNK(os.stat(seg, dir_fd=dfd, follow_symlinks=False).st_mode):
                                return None, "symlink"
                        except OSError:
                            pass
                    return None, "unreadable"
                os.close(dfd)
                dfd = nxt
            try:
                fd = os.open(walk[-1], leaf_flags, dir_fd=dfd)
            except OSError as exc:
                return None, ("symlink" if exc.errno == errno.ELOOP else "unreadable")
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not_regular"
        if require_single_link and st.st_nlink != 1:
            return None, "hardlink"
        if st.st_size > max_bytes:
            return None, "too_large"
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except (OSError, ValueError):
        return None, "unreadable"
    finally:
        if dfd >= 0:
            os.close(dfd)
        if fd >= 0:
            os.close(fd)
    return (None, "too_large") if len(data) > max_bytes else (data, None)

def _read_small_regular_text(
    path: Path,
    max_bytes: int = 4096,
    *,
    anchor_dir: Optional[Path] = None,
    reject_dir_symlinks: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    raw, err = _read_regular_bytes_nofollow(
        path, max_bytes=max_bytes, anchor_dir=anchor_dir, reject_dir_symlinks=reject_dir_symlinks
    )
    if err is not None or raw is None or b"\x00" in raw:
        return None, err or "unreadable"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "invalid_utf8"

def _lstat_mode(path: Union[str, Path]) -> Optional[int]:
    try:
        return os.lstat(path).st_mode
    except (OSError, ValueError):
        return None

def _is_non_symlink_dir(path: Union[str, Path]) -> bool:
    mode = _lstat_mode(path)
    return mode is not None and not stat.S_ISLNK(mode) and stat.S_ISDIR(mode)

def _check_git_dir_contents(git_dir: Path, names: Tuple[str, ...]) -> Tuple[Optional[str], Optional[str]]:
    for name in names:
        inner = git_dir / name
        if not os.path.lexists(inner):
            continue
        mode = _lstat_mode(inner)
        if mode is None or stat.S_ISLNK(mode):
            return "shared_git_dir", f"worker .git/{name} is unreadable or symlink"
    alternates = git_dir / "objects" / "info" / "alternates"
    if os.path.lexists(alternates):
        alt_text, alt_err = _read_small_regular_text(alternates, anchor_dir=git_dir)
        if alt_err is not None or alt_text is None or alt_text.strip():
            return "shared_git_dir", "worker .git alternates entry is invalid or non-empty"
    return None, None

def _check_git_index_flags(index_path: Path, *, anchor_dir: Path) -> Tuple[Optional[str], Optional[str]]:
    """Inspect .git/index in Python for assume-unchanged (0x8000) and skip-worktree (ext 0x4000)."""
    if not os.path.lexists(index_path):
        return None, None
    data, err = _read_regular_bytes_nofollow(index_path, max_bytes=32 * 1024 * 1024, anchor_dir=anchor_dir)
    if err is not None or data is None or len(data) < 12 or data[:4] != b"DIRC":
        return "worktree_unreadable", f"unable to read git index safely: {err or 'malformed header'}"
    ver, count = struct.unpack(">II", data[4:12])
    if ver not in (2, 3, 4):
        return "index_flag_rejected", f"unsupported git index version {ver}"
    pos = 12
    for _ in range(count):
        if pos + 62 > len(data):
            return "worktree_unreadable", "truncated git index entry"
        flags = struct.unpack(">H", data[pos + 60 : pos + 62])[0]
        if flags & 0x8000:
            return "index_flag_rejected", "disallowed git index assume-unchanged flag"
        hdr = 62
        if ver >= 3 and (flags & 0x4000):
            if pos + 64 > len(data):
                return "worktree_unreadable", "truncated extended git index entry"
            if struct.unpack(">H", data[pos + 62 : pos + 64])[0] & 0x4000:
                return "index_flag_rejected", "disallowed git index skip-worktree flag"
            hdr = 64
        p = pos + hdr
        if ver == 4:
            while p < len(data) and (data[p] & 0x80):
                p += 1
            p += 1
        nul = data.find(b"\x00", p)
        if nul < 0:
            return "worktree_unreadable", "unterminated git index entry path"
        pos = (nul + 1) if ver == 4 else (pos + (nul - pos + 1) + ((8 - ((nul - pos + 1) % 8)) % 8))
    return None, None

def _resolve_common_git_dir_pure(
    repo_path: Union[str, Path], *, reject_symlink_components: bool
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve a repository's common git dir purely on disk without invoking git."""
    repo_dir = Path(repo_path)
    if reject_symlink_components and _has_symlink_component(repo_dir):
        return None, "shared_git_dir", "registered repo path contains a symlink component"
    if not _is_non_symlink_dir(repo_dir):
        return None, "shared_git_dir", "registered repo path must be a non-symlink directory"
    dot_git = repo_dir / ".git"
    if os.path.lexists(dot_git):
        if not _is_non_symlink_dir(dot_git):
            return None, "shared_git_dir", "registered repo .git must be a non-symlink directory"
        common = dot_git
    else:
        hm = _lstat_mode(repo_dir / "HEAD")
        if hm is None or stat.S_ISLNK(hm) or not stat.S_ISREG(hm) or not _is_non_symlink_dir(repo_dir / "objects"):
            return None, "shared_git_dir", "registered repo lacks valid .git or bare git layout"
        common = repo_dir
    err, detail = _check_git_dir_contents(common, ("objects", "refs", "HEAD", "config", "hooks", "worktrees"))
    return (None, err, detail) if err is not None else (os.path.realpath(str(common)), None, None)

def _is_safe_git_ref_name(ref_name: str) -> bool:
    return (
        bool(ref_name)
        and ref_name.startswith("refs/")
        and not _has_control_chars(ref_name)
        and "\\" not in ref_name
        and not any(ch.isspace() for ch in ref_name)
        and not ref_name.endswith("/")
        and "//" not in ref_name
        and all(p and p not in (".", "..") and not p.startswith(".") for p in ref_name.split("/"))
    )

def _resolve_head_sha_from_git_dirs(
    git_dir: Path, common_dir: Path, *, reject_dir_symlinks: bool = True
) -> Tuple[Optional[str], Optional[str]]:
    """Read HEAD text from git_dir and resolve refs/packed-refs from common_dir without git; 40-hex only."""
    anchor_g = None if reject_dir_symlinks else git_dir
    anchor_c = None if reject_dir_symlinks else common_dir
    text, err = _read_small_regular_text(git_dir / "HEAD", anchor_dir=anchor_g, reject_dir_symlinks=reject_dir_symlinks)
    if err is not None or text is None:
        return None, f"HEAD invalid: {err}"
    cur, seen = text.strip(), set()
    for _ in range(8):
        if _HEX40_RE.match(cur):
            return cur.lower(), None
        if not cur.startswith("ref:"):
            return None, "HEAD did not resolve to a 40-hex commit SHA"
        ref = cur[4:].strip()
        if not _is_safe_git_ref_name(ref) or ref in seen:
            return None, f"invalid or cyclic symbolic ref: {ref!r}"
        seen.add(ref)
        loose = common_dir / ref
        if os.path.lexists(loose):
            if reject_dir_symlinks and _has_symlink_component(loose):
                return None, f"ref path contains a symlink component: {ref}"
            lt, le = _read_small_regular_text(loose, anchor_dir=anchor_c, reject_dir_symlinks=reject_dir_symlinks)
            if le is not None or lt is None:
                return None, f"loose ref {ref} invalid: {le}"
            cur = lt.strip()
            continue
        packed = common_dir / "packed-refs"
        if os.path.lexists(packed):
            pt, pe = _read_small_regular_text(packed, max_bytes=16 * 1024 * 1024, anchor_dir=anchor_c, reject_dir_symlinks=reject_dir_symlinks)
            if pe is not None or pt is None:
                return None, f"packed-refs invalid: {pe}"
            for line in pt.splitlines():
                s = line.strip()
                if not s or s.startswith(("#", "^")):
                    continue
                parts = s.split(None, 1)
                if len(parts) == 2 and parts[1] == ref:
                    return (parts[0].lower(), None) if _HEX40_RE.match(parts[0]) else (None, "packed-refs entry is not 40-hex")
        return None, f"unresolvable HEAD ref: {ref}"
    return None, "symbolic ref depth exceeded"

@dataclass(frozen=True)

class ValidatedWorktreeGit:
    is_linked: bool
    git_dir: Path
    common_dir: Path
    source_repo: Path
    head_sha: Optional[str]

def resolve_worktree_git_source(
    worker_dir: Path,
    *,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
) -> Tuple[Optional[ValidatedWorktreeGit], Optional[str], Optional[str]]:
    """Single pure-Python entry validator for both linked worktrees (.git file) and legacy standalone clones (.git dir)."""
    w_mode = _lstat_mode(worker_dir)
    if w_mode is None:
        return None, "invalid_worker_path", "worker_path does not exist or is unreadable"
    if stat.S_ISLNK(w_mode):
        return (None, "shared_git_dir", "linked worktree path must not be a symlink") if _is_linked_worktree_dot_git(worker_dir) else (None, "symlink_rejected", "worker_path itself must not be a symlink")
    if not stat.S_ISDIR(w_mode):
        return None, "invalid_worker_path", "worker_path must be a directory"

    dot_git = worker_dir / ".git"
    dg_mode = _lstat_mode(dot_git)
    if dg_mode is None or stat.S_ISLNK(dg_mode):
        return None, "shared_git_dir", "worker .git missing or symlink"
    worker_real = os.path.realpath(str(worker_dir))

    if stat.S_ISREG(dg_mode):
        if main_repo_path is None or not isinstance(expected_worktree_path, (str, Path)) or not str(expected_worktree_path).strip():
            return None, "shared_git_dir", "linked worktree requires registered repo and recorded submit worktree_path"
        if _has_symlink_component(worker_dir) or _has_symlink_component(expected_worktree_path):
            return None, "shared_git_dir", "linked worktree path contains a symlink component"
        if not _is_non_symlink_dir(expected_worktree_path) or worker_real != os.path.realpath(str(expected_worktree_path)):
            return None, "shared_git_dir", "linked worktree path does not match recorded submit worktree_path"
        dg_text, read_err = _read_small_regular_text(dot_git, reject_dir_symlinks=True)
        raw_line = dg_text.strip() if dg_text is not None else ""
        if read_err is not None or "\n" in raw_line or not raw_line.startswith("gitdir:"):
            return None, "shared_git_dir", "worker .git file must contain a single gitdir pointer"
        declared = raw_line[7:].strip()
        if not declared or _has_control_chars(declared) or _has_symlink_component(declared, base_dir=worker_dir):
            return None, "shared_git_dir", "linked worktree gitdir target is invalid or contains symlink"
        raw_gd = declared if os.path.isabs(declared) else os.path.normpath(os.path.join(str(worker_dir), declared))
        if not _is_non_symlink_dir(raw_gd):
            return None, "shared_git_dir", "linked worktree gitdir target must be a non-symlink directory"
        gd_real = os.path.realpath(raw_gd)

        main_common, m_err, m_detail = _resolve_common_git_dir_pure(main_repo_path, reject_symlink_components=True)
        if m_err is not None or main_common is None:
            return None, m_err or "shared_git_dir", m_detail
        wt_root = os.path.join(main_common, "worktrees")
        if (
            worker_real == os.path.realpath(str(main_repo_path))
            or _has_symlink_component(wt_root)
            or not _is_non_symlink_dir(wt_root)
            or os.path.dirname(gd_real) != os.path.realpath(wt_root)
        ):
            return None, "shared_git_dir", "linked worktree gitdir does not resolve under registered repo common git dir"
        gd_path = Path(gd_real)
        c_err, c_detail = _check_git_dir_contents(gd_path, ("commondir", "gitdir", "HEAD", "index", "config", "hooks", "objects", "refs"))
        if c_err is not None:
            return None, c_err, c_detail
        for ptr_name, expected in (("gitdir", os.path.realpath(str(dot_git))), ("commondir", main_common)):
            pr, pe = _read_small_regular_text(gd_path / ptr_name, reject_dir_symlinks=True)
            pv = pr.strip() if pr is not None else ""
            if pe is not None or not pv or "\n" in pv or _has_control_chars(pv) or _has_symlink_component(pv, base_dir=gd_real):
                return None, "shared_git_dir", f"linked worktree admin {ptr_name} invalid"
            pabs = pv if os.path.isabs(pv) else os.path.normpath(os.path.join(gd_real, pv))
            if os.path.realpath(pabs) != expected:
                return None, "shared_git_dir", f"linked worktree admin {ptr_name} mismatches expected path"
        head_sha, _ = _resolve_head_sha_from_git_dirs(gd_path, Path(main_common), reject_dir_symlinks=True)
        return ValidatedWorktreeGit(True, gd_path, Path(main_common), Path(os.path.realpath(str(main_repo_path))), head_sha), None, None

    if not stat.S_ISDIR(dg_mode) or os.path.lexists(dot_git / "commondir"):
        return None, "shared_git_dir", "worker .git must be an isolated directory or valid linked worktree file"
    c_err, c_detail = _check_git_dir_contents(dot_git, ("objects", "refs", "HEAD", "config", "hooks"))
    if c_err is not None:
        return None, c_err, c_detail
    if main_repo_path is not None:
        main_common, m_err, m_detail = _resolve_common_git_dir_pure(main_repo_path, reject_symlink_components=False)
        if m_err is not None or main_common is None:
            return None, m_err or "shared_git_dir", m_detail
        if worker_real == os.path.realpath(str(main_repo_path)) or os.path.realpath(str(dot_git)) == main_common:
            return None, "shared_git_dir", "worker tree shares .git common dir with main repo"
    head_sha, _ = _resolve_head_sha_from_git_dirs(dot_git, dot_git, reject_dir_symlinks=False)
    return ValidatedWorktreeGit(False, dot_git, dot_git, worker_dir, head_sha), None, None

def _ensure_and_fetch_clean_repo(
    source_repo: Path,
    *,
    state_dir: Optional[Union[str, Path]],
    runner: Optional[RunnerFn],
    snapshot_roots: List[str],
    git_cmd: str = "git",
    include_source_head: bool = True,
) -> Tuple[Optional[Path], Optional[str], Optional[str], Optional[str]]:
    """Fetch source_repo into an engine-exclusive clean bare repo (no hooks, no lazy fetch, no global/system config)."""
    if isinstance(runner, _AcceptGit) and runner.tries > 1:
        # Repeat the whole step, so that no pause holds the clean repo lock: a last check waits for it under the ledger lock.
        return runner.repeat(lambda once: _ensure_and_fetch_clean_repo(
            source_repo, state_dir=state_dir, runner=once, snapshot_roots=snapshot_roots, git_cmd=git_cmd,
            include_source_head=include_source_head,
        ), DEFAULT_CMD_TIMEOUT_S)
    source_real = os.path.realpath(str(source_repo))
    if state_dir is not None:
        base = Path(os.path.realpath(str(state_dir))) / "clean-repos"
        if os.path.islink(base):
            return None, None, "git_error", "clean-repos directory must not be a symlink"
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = hashlib.sha256(source_real.encode("utf-8")).hexdigest()[:24]
        clean_dir, clean_home, lock_path = base / f"{key}.git", str(base / "home"), base / f"{key}.lock"
    else:
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="workro-clean-"))
        snapshot_roots.append(tmp)
        clean_dir, clean_home, lock_path = Path(tmp) / "repo.git", os.path.join(tmp, "home"), Path(tmp) / "repo.lock"
    if os.path.islink(clean_dir) or os.path.islink(clean_home):
        return None, None, "git_error", "engine clean repo path must not be a symlink"
    os.makedirs(clean_home, exist_ok=True, mode=0o700)
    git_env = _clean_git_env(clean_home)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            if not (clean_dir / "HEAD").is_file():
                clean_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    ires, ierr = _invoke_runner(runner, [git_cmd, "init", "--bare", "--template=", str(clean_dir)], env=git_env)
                except _GitNoAnswer:
                    shutil.rmtree(clean_dir, ignore_errors=True)  # Half a repo with a HEAD file would skip the next init.
                    raise
                if ierr is not None or ires is None or ires.returncode != 0:
                    return None, None, "git_error", _redact_error_text(ierr or (ires.stderr.strip() if ires else "git init --bare failed"))
                shutil.rmtree(clean_dir / "hooks", ignore_errors=True)
            refspecs = ["+refs/heads/*:refs/heads/src/heads/*", "+refs/tags/*:refs/tags/src/*"]  # Git takes only commits below refs/heads.
            if include_source_head:
                refspecs.append("+HEAD:refs/heads/src/HEAD")
            elif (clean_dir / "refs" / "heads" / "src" / "HEAD").is_file() or (clean_dir / "packed-refs").is_file():
                ures, uerr = _invoke_runner(runner, [git_cmd, "-C", str(clean_dir), "update-ref", "-d", "refs/heads/src/HEAD"], env=git_env)
                if uerr is not None or ures is None or ures.returncode != 0:
                    return None, None, "git_error", _redact_error_text(uerr or (ures.stderr.strip() if ures else "git update-ref -d failed"))
            fres, ferr = _invoke_runner(
                runner,
                [git_cmd, "-C", str(clean_dir), "-c", "protocol.ext.allow=never", "fetch", "--no-tags", "--prune", "--", source_real, *refspecs],
                env=git_env,
            )
            if ferr is not None or fres is None or fres.returncode != 0:
                return None, None, "fetch_failed", _redact_error_text(ferr or (fres.stderr.strip() if fres else "git fetch failed"))
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
    return clean_dir, clean_home, None, None

def _verify_tip_in_clean_repo(
    clean_repo_dir: Path, tip_sha: str, *, clean_home: Optional[str], runner: Optional[RunnerFn], git_cmd: str = "git"
) -> Tuple[Optional[str], Optional[str]]:
    """Verify tip_sha is a valid commit reachable from fetched refs inside the engine clean repo."""
    git_env = _clean_git_env(clean_home)
    vres, verr = _invoke_runner(runner, [git_cmd, "-C", str(clean_repo_dir), "rev-parse", "--verify", f"{tip_sha}^{{commit}}"], env=git_env)
    if verr is not None or vres is None or vres.returncode != 0 or vres.stdout.strip().lower() != tip_sha:
        return "unreachable_tip", "tip SHA is not a valid commit in the engine clean repo"
    # Not all of refs/heads/src: an older engine left tags below refs/heads/src/tags, and no fetch prunes them.
    fetched = ("refs/heads/src/heads", "refs/heads/src/HEAD", "refs/tags/src")
    rres, rerr = _invoke_runner(runner, [git_cmd, "-C", str(clean_repo_dir), "for-each-ref", "--contains", tip_sha, "--count=1", *fetched], env=git_env)
    if rerr is not None or rres is None or rres.returncode != 0 or not rres.stdout.strip():
        return "unreachable_tip", "tip SHA is not reachable from any fetched ref in the engine clean repo"
    return None, None

def _source_head_is_resolvable(source_repo: Path) -> bool:
    common, err, _ = _resolve_common_git_dir_pure(source_repo, reject_symlink_components=False)
    return err is None and common is not None and _resolve_head_sha_from_git_dirs(Path(common), Path(common), reject_dir_symlinks=False)[0] is not None

def extract_and_verify_worktree_tip(
    worker_path: Union[str, Path],
    *,
    state_dir: Optional[Union[str, Path]],
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
    git_cmd: str = "git",
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate worktree layout, read 40-hex HEAD without git, and verify reachability in the engine clean repo."""
    wt_git, val_err, val_detail = resolve_worktree_git_source(
        Path(worker_path), main_repo_path=main_repo_path, expected_worktree_path=expected_worktree_path
    )
    if val_err is not None or wt_git is None:
        return None, val_err or "shared_git_dir", val_detail
    if wt_git.head_sha is None:
        return None, "invalid_worktree_tip", "worktree HEAD did not resolve to a valid 40-hex commit SHA"
    roots: List[str] = []
    try:
        c_dir, c_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
            wt_git.source_repo, state_dir=state_dir, runner=runner, snapshot_roots=roots,
            git_cmd=git_cmd, include_source_head=_source_head_is_resolvable(wt_git.source_repo),
        )
        if f_err is not None or c_dir is None:
            return None, ("shared_git_dir" if wt_git.is_linked else "unreachable_worktree_tip"), f_detail
        r_err, r_detail = _verify_tip_in_clean_repo(c_dir, wt_git.head_sha, clean_home=c_home, runner=runner, git_cmd=git_cmd)
        if r_err is not None:
            return None, ("shared_git_dir" if wt_git.is_linked else "unreachable_worktree_tip"), r_detail
        return wt_git.head_sha, None, None
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)

def _scan_worktree_filesystem(
    worker_dir: Path,
) -> Tuple[Optional[Dict[str, Path]], Optional[str], Optional[str]]:
    disk_files: Dict[str, Path] = {}
    stack: List[Tuple[Path, str]] = [(worker_dir, "")]
    while stack:
        current_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return None, "worktree_unreadable", f"unable to read directory {rel_prefix or '.'}"

        for entry in entries:
            name = entry.name
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
            if rel_prefix == "" and name == ".git":
                continue
            if name.lower() == ".git":
                return None, "forbidden_git_path", f"forbidden .git path component: {rel_posix}"

            full_path = current_dir / name
            try:
                st = os.lstat(full_path)
            except OSError:
                return None, "worktree_unreadable", f"unable to stat entry: {rel_posix}"

            mode = st.st_mode
            if stat.S_ISLNK(mode):
                return None, "symlink_rejected", f"symlink rejected: {rel_posix}"
            if stat.S_ISDIR(mode):
                valid_dir, derr = _validate_git_literal_path(rel_posix)
                if derr is not None or valid_dir is None:
                    return None, derr or "invalid_path", f"invalid directory path: {rel_posix!r}"
                stack.append((full_path, rel_posix))
            elif stat.S_ISREG(mode):
                valid_file, ferr = _validate_git_literal_path(rel_posix)
                if ferr is not None or valid_file is None:
                    return None, ferr or "invalid_path", f"invalid file path: {rel_posix!r}"
                disk_files[valid_file] = full_path
            else:
                return None, "non_regular_file_rejected", f"non-regular file rejected: {rel_posix}"

    return disk_files, None, None

def _git_blob_hash(file_path: Path, expected_hex_len: int) -> Optional[str]:
    try:
        data = file_path.read_bytes()
    except OSError:
        return None
    header = f"blob {len(data)}\x00".encode("ascii")
    if expected_hex_len == 64:
        return hashlib.sha256(header + data).hexdigest()
    return hashlib.sha1(header + data).hexdigest()

def _parse_git_diff_raw_z(raw_output: str) -> Tuple[List[Tuple[str, str, str, str]], Optional[str]]:
    if not raw_output:
        return [], None
    tokens = raw_output.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2 != 0:
        return [], "malformed git diff --raw -z output"
    rows: List[Tuple[str, str, str, str]] = []
    for idx in range(0, len(tokens), 2):
        meta, path = tokens[idx], tokens[idx + 1]
        if not meta.startswith(":"):
            return [], f"unexpected git diff --raw header: {meta!r}"
        parts = meta[1:].split()
        if len(parts) < 5:
            return [], f"incomplete git diff --raw header: {meta!r}"
        rows.append((parts[0], parts[1], parts[4], path))
    return rows, None

def _parse_git_ls_tree_z(raw_output: str) -> Tuple[Dict[str, Tuple[str, str, str]], Optional[str]]:
    if not raw_output:
        return {}, None
    tokens = raw_output.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    tree: Dict[str, Tuple[str, str, str]] = {}
    for rec in tokens:
        if "\t" not in rec:
            return {}, f"malformed git ls-tree entry: {rec!r}"
        meta, path = rec.split("\t", 1)
        parts = meta.split(" ")
        if len(parts) != 3:
            return {}, f"malformed git ls-tree metadata: {meta!r}"
        mode, obj_type, obj_sha = parts
        if _normalize_git_sha(obj_sha) is None:
            return {}, f"invalid object SHA in git ls-tree: {obj_sha!r}"
        if path in tree:
            return {}, f"duplicate path in git ls-tree: {path!r}"
        tree[path] = (mode, obj_type, obj_sha.lower())
    return tree, None

def _load_and_validate_verdict_file(
    verdict_path: Path,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str], Optional[str]]:
    """Strictly read & validate read-only verdict JSON file; returns (verdict_doc, canonical_sha, err_reason, err_detail)."""
    try:
        st = os.lstat(verdict_path)
    except OSError:
        return None, None, "missing_verdict_file", "declared verdict_file does not exist"
    if stat.S_ISLNK(st.st_mode):
        return None, None, "symlink_rejected", "verdict_file must not be a symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, None, "non_regular_file_rejected", "verdict_file must be a regular file"
    try:
        raw = verdict_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, None, "invalid_verdict_file", "verdict_file is unreadable or not valid UTF-8"

    doc, json_err = _loads_json_strict(raw)
    if json_err is not None or doc is None:
        return None, None, "invalid_verdict_file", json_err or "verdict_file is not valid JSON"

    clean_v, v_reason, v_detail = _validate_strict_verdict(doc)
    if v_reason is not None or clean_v is None:
        return None, None, v_reason or "invalid_verdict_schema", v_detail

    return clean_v, _canonical_sha256(clean_v), None, None

def _review_diff_outputs(
    repo_path: Union[str, Path], base: str, tip: str, runner: Optional[RunnerFn],
) -> Optional[Tuple[str, str]]:
    """Return the stable listing for the binding and the patch for read evidence and patch-id."""
    git = ["git", "-C", str(repo_path)]
    listing, err = _invoke_runner(runner, [*git, *diff_digest_args(base, tip)], env=_clean_git_env())
    if err is not None or listing is None or listing.returncode != 0:
        return None
    patch, err = _invoke_runner(
        runner, [*git, "-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{base}..{tip}"],
        env=_clean_git_env(),
    )
    if err is not None or patch is None or patch.returncode != 0:
        return None
    return listing.stdout, patch.stdout

def compute_diff_sha256(
    repo_path: Union[str, Path],
    base_sha: str,
    tip_sha: str,
    *,
    runner: Optional[RunnerFn] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    norm_base = _normalize_git_sha(base_sha)
    norm_tip = _normalize_git_sha(tip_sha)
    if norm_base is None or norm_tip is None:
        return None, None, "invalid_sha"
    outputs = _review_diff_outputs(repo_path, norm_base, norm_tip, runner)
    if outputs is None:
        return None, None, "diff_compute_failed"
    listing, patch = outputs
    return hashlib.sha256(listing.encode("utf-8")).hexdigest(), patch, None

__all__ = [name for name in globals() if not name.startswith("__")]
