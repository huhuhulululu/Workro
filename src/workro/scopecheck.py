"""Read-only task-intake scope check against git-tracked repository files."""

from __future__ import annotations

import argparse, ast, json, os, posixpath, re, subprocess, sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

from workro.accept_paths import path_within_owned_files

EXIT_OK = 0
EXIT_OUTSIDE = 3
_MAX_COMPANION_TEST_BYTES = 1024 * 1024

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PYTHON_SHEBANG_RE = re.compile(
    rb"#![ \t]*(?:[^ \t\r\n]*/)?(?:env[ \t]+(?:(?:-S|--split-string)[ \t]+)?(?:[^ \t\r\n]*/)?)?"
    rb"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)*)?(?=[ \t\r\n]|$)"
)
_INLINE_CODE_RE = re.compile(r"(?<!`)`([^`\r\n]+)`(?!`)")
_FENCE_OPEN_RE = re.compile(r"^(`{3,})")
_FENCE_CLOSE_RE = re.compile(r"^(`{3,})[ \t]*$")
_GIT_ENV_STRIP = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_SUPER_PREFIX",
})


class GitCommandFailed(ValueError):
    """A local git command failed, so the check has no answer about the task."""


def _strip_fenced_blocks(text: str) -> str:
    out: List[str] = []
    fence = 0
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if fence == 0:
            match = _FENCE_OPEN_RE.match(stripped)
            if match:
                fence = len(match.group(1))
                continue
            out.append(line)
        else:
            match = _FENCE_CLOSE_RE.match(stripped)
            if match and len(match.group(1)) >= fence:
                fence = 0
    return "\n".join(out)


def _normalize_path(raw: str, real_repo: Optional[str] = None) -> Optional[str]:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if os.path.isabs(cleaned):
        if real_repo is None:
            return posixpath.normpath(cleaned.replace("\\", "/"))
        try:
            rel = os.path.relpath(os.path.realpath(cleaned), real_repo)
        except ValueError:
            return None
        return None if rel in (".", "..") or rel.startswith(".." + os.sep) else rel.replace(os.sep, "/")
    norm = posixpath.normpath(cleaned.replace("\\", "/"))
    return None if norm in (".", "..") or norm.startswith("../") else norm


def _allowed_set(allowed_files: Iterable[str], real_repo: Optional[str] = None) -> Set[str]:
    return {norm for raw in allowed_files for norm in (_normalize_path(str(raw), real_repo),) if norm}


def _allowed_patterns(allowed_files: Iterable[str], real_repo: Optional[str] = None) -> List[str]:
    patterns: List[str] = []
    for raw in allowed_files:
        norm = _normalize_path(str(raw), real_repo)
        if norm is not None:
            patterns.append(norm)
    return patterns


def _text_contains_identifier(text: str, ident: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(ident) + r"(?![A-Za-z0-9_])", text) is not None


def extract_identifiers(
    task_text: str, allowed_files: Iterable[str] = (), *, repo_root: Optional[Union[str, os.PathLike]] = None
) -> List[str]:
    """Return unique backtick-marked identifiers, skipping allowed file paths."""
    real_repo = os.path.realpath(os.fspath(repo_root)) if repo_root is not None else None
    allowed = _allowed_set(allowed_files, real_repo)
    seen: Set[str] = set()
    identifiers: List[str] = []
    for match in _INLINE_CODE_RE.finditer(_strip_fenced_blocks(task_text)):
        token = match.group(1).strip()
        if not token:
            continue
        norm = _normalize_path(token, real_repo)
        if (norm is not None and norm in allowed) or not _IDENT_RE.fullmatch(token):
            continue
        if token not in seen:
            seen.add(token)
            identifiers.append(token)
    return identifiers


def _git_root_env(real_repo: str, git_cmd: str = "git") -> Dict[str, str]:
    if not os.path.isdir(real_repo):
        raise ValueError(f"repo path is not a directory: {real_repo}")
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        top = subprocess.run([git_cmd, "-C", real_repo, "rev-parse", "--show-toplevel"], env=env, capture_output=True, check=False)
    except OSError as exc:
        raise GitCommandFailed(f"git rev-parse failed for {real_repo}: {exc}") from exc
    # A root without a .git entry can never pass. With one, a non-zero exit is a failed command.
    if top.returncode != 0 and os.path.lexists(os.path.join(real_repo, ".git")):
        raise GitCommandFailed(f"git rev-parse failed for: {real_repo}")
    if top.returncode != 0 or os.path.realpath(os.fsdecode(top.stdout).strip()) != real_repo:
        raise ValueError(f"repo path must be git repository root: {real_repo}")
    return env


def _git(real_repo: str, git_cmd: str, env: Dict[str, str], args: List[str], what: str, stdin: Optional[bytes] = None, *, no_rc: Optional[int] = None) -> bytes:
    """Return stdout. ``no_rc`` is the exit status with which git clearly answers no."""
    try:
        proc = subprocess.run([git_cmd, "-C", real_repo, *args], env=env, input=stdin, capture_output=True, check=False)
    except OSError as exc:
        raise GitCommandFailed(f"{what} failed for {real_repo}: {exc}") from exc
    if proc.returncode != 0:
        error = ValueError if proc.returncode == no_rc else GitCommandFailed
        raise error(f"{what} failed for: {real_repo}")
    return proc.stdout


def _git_tracked_files(real_repo: str, git_cmd: str = "git") -> List[str]:
    env = _git_root_env(real_repo, git_cmd)
    listed = _git(real_repo, git_cmd, env, ["ls-files", "-z"], "git ls-files")
    return sorted(posixpath.normpath(p) for p in os.fsdecode(listed).split("\0") if p)


def _resolve_base_commit(real_repo: str, base_sha: Any, git_cmd: str, env: Dict[str, str]) -> str:
    """Fail closed unless base_sha names a commit; never let it be parsed as an option."""
    if not isinstance(base_sha, str) or not base_sha.strip() or base_sha.startswith("-") or any(c.isspace() or ord(c) < 32 for c in base_sha):
        raise ValueError(f"invalid base_sha: {base_sha!r}")
    out = _git(real_repo, git_cmd, env, ["rev-parse", "--verify", "--quiet", f"{base_sha}^{{commit}}"], f"base_sha {base_sha!r} is not a commit: git rev-parse", no_rc=1)
    commit = os.fsdecode(out).strip()
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
        raise ValueError(f"invalid base_sha: {base_sha!r}")
    return commit


def _commit_regular_blobs(real_repo: str, commit: str, git_cmd: str, env: Dict[str, str]) -> Dict[str, str]:
    """Map path -> blob id for regular files (100644/100755) in commit; skip symlinks and gitlinks."""
    listed = _git(real_repo, git_cmd, env, ["ls-tree", "-r", "-z", "--full-tree", commit], "git ls-tree")
    blobs: Dict[str, str] = {}
    for entry in listed.split(b"\0"):
        if not entry:
            continue
        meta, sep, path = entry.partition(b"\t")
        fields = meta.split(b" ")
        if not sep or len(fields) != 3:
            raise GitCommandFailed(f"unexpected git ls-tree output for: {real_repo}")
        if fields[0] in (b"100644", b"100755") and fields[1] == b"blob":
            blobs[posixpath.normpath(os.fsdecode(path))] = fields[2].decode("ascii")
    return blobs


def _read_commit_blobs(real_repo: str, entries: List[Tuple[str, str, bool]], git_cmd: str, env: Dict[str, str]) -> Iterable[Tuple[str, bool, bytes]]:
    """Read blobs from the object store with a single git cat-file --batch process."""
    if not entries:
        return
    out = _git(real_repo, git_cmd, env, ["cat-file", "--batch"], "git cat-file", "".join(f"{oid}\n" for _, oid, _ in entries).encode("ascii"))
    pos = 0
    for rel, oid, under_tests in entries:
        nl = out.find(b"\n", pos)
        header = out[pos:nl].split(b" ") if nl >= 0 else []
        if len(header) != 3 or header[0] != oid.encode("ascii") or header[1] != b"blob" or not header[2].isdigit():
            raise GitCommandFailed(f"unexpected git cat-file output for: {real_repo}")
        size = int(header[2])
        data, pos = out[nl + 1:nl + 1 + size], nl + 2 + size
        if len(data) != size:
            raise GitCommandFailed(f"truncated git cat-file output for: {real_repo}")
        yield rel, under_tests, data


def _read_worktree_files(real_repo: str, entries: List[Tuple[str, Any, bool]]) -> Iterable[Tuple[str, bool, bytes]]:
    prefix = real_repo if real_repo.endswith(os.sep) else real_repo + os.sep
    for rel, _, under_tests in entries:
        full = os.path.join(real_repo, rel)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        real_full = os.path.realpath(full)
        if not real_full.startswith(prefix):
            continue
        try:
            with open(real_full, "rb") as fh:
                yield rel, under_tests, fh.read()
        except OSError:
            continue


def _allowed_workro_modules(allowed: Set[str]) -> List[str]:
    """Return sorted dotted workro module names for allowed Python files under src/workro/."""
    modules: Set[str] = set()
    for rel in allowed:
        if not (rel.startswith("src/workro/") and rel.endswith(".py")):
            continue
        sub = rel[len("src/workro/"):-3]
        parts = sub.split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if any(not _IDENT_RE.fullmatch(part) for part in parts):
            continue
        modules.add("workro" if not parts else "workro." + ".".join(parts))
    return sorted(modules)


def _add_module_prefixes(target: Set[str], dotted: str) -> None:
    parts = dotted.split(".")
    for idx in range(1, len(parts) + 1):
        target.add(".".join(parts[:idx]))


def _extract_workro_imports(text: str) -> Set[str]:
    """Parse source with ast and return imported workro modules without executing code."""
    imported: Set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name
                if mod == "workro" or mod.startswith("workro."):
                    _add_module_prefixes(imported, mod)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            mod = node.module
            if mod is None:
                continue
            if mod == "workro" or mod.startswith("workro."):
                _add_module_prefixes(imported, mod)
                for alias in node.names:
                    if alias.name != "*":
                        imported.add(f"{mod}.{alias.name}")
    return imported


def check_scope(
    task_text: str,
    allowed_files: Iterable[str],
    repo_root: Union[str, os.PathLike],
    *,
    git_cmd: str = "git",
    base_sha: Optional[str] = None,
) -> Dict[str, Any]:
    """Search files outside allowed_files for task backtick identifiers and companion tests.

    With base_sha, only regular-file blobs of that commit are read, from the git object
    store; the working tree is never consulted. Without it, git-tracked working-tree
    files are read (legacy behaviour).
    """
    real_repo = os.path.realpath(os.fspath(repo_root))
    allowed_list = list(allowed_files)
    allowed_literals = _allowed_set(allowed_list, real_repo)
    allowed_patterns = _allowed_patterns(allowed_list, real_repo)
    if base_sha is None:
        env: Dict[str, str] = {}
        tracked: Dict[str, Any] = dict.fromkeys(_git_tracked_files(real_repo, git_cmd=git_cmd))
    else:
        env = _git_root_env(real_repo, git_cmd)
        tracked = _commit_regular_blobs(real_repo, _resolve_base_commit(real_repo, base_sha, git_cmd, env), git_cmd, env)
    identifiers = extract_identifiers(task_text, allowed_literals, repo_root=real_repo)
    allowed_rels = {rel for rel in tracked if path_within_owned_files(rel, allowed_patterns)}
    modules = _allowed_workro_modules(allowed_rels)
    if not identifiers and not modules:
        return {"ok": True, "outside": {}}
    outside: Dict[str, List[str]] = {}
    companion_tests: Dict[str, List[str]] = {}
    not_parseable_tests: List[str] = []
    candidates: List[Tuple[str, Any, bool]] = []
    for rel in sorted(tracked):
        if rel in allowed_rels:
            continue
        under_tests = bool(modules) and rel.startswith("tests/")
        if identifiers or under_tests:
            candidates.append((rel, tracked[rel], under_tests))
    source = (
        _read_worktree_files(real_repo, candidates)
        if base_sha is None
        else _read_commit_blobs(real_repo, candidates, git_cmd, env)
    )
    for rel, under_tests, data in source:
        check_test = under_tests and (
            rel.lower().endswith(".py") or _PYTHON_SHEBANG_RE.match(data) is not None
        )
        if b"\x00" in data:
            if check_test and len(data) <= _MAX_COMPANION_TEST_BYTES:
                not_parseable_tests.append(rel)
            continue
        text = data.decode("utf-8", errors="replace")
        for ident in identifiers:
            if _text_contains_identifier(text, ident):
                outside.setdefault(ident, []).append(rel)
        if not check_test:
            continue
        if len(data) > _MAX_COMPANION_TEST_BYTES:
            continue
        try:
            test_text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            not_parseable_tests.append(rel)
            continue
        try:
            imported = _extract_workro_imports(test_text)
        except (SyntaxError, ValueError, RecursionError):
            not_parseable_tests.append(rel)
            continue
        for mod in modules:
            if mod in imported:
                companion_tests.setdefault(mod, []).append(rel)
    result: Dict[str, Any] = {
        # Unlisted companion tests are advisory: only outside references refuse.
        "ok": not outside,
        "outside": {k: outside[k] for k in sorted(outside)},
    }
    if companion_tests:
        result["companion_tests"] = {k: companion_tests[k] for k in sorted(companion_tests)}
    if not_parseable_tests:
        result["not_parseable_tests"] = sorted(not_parseable_tests)
    return result


def check_intake_scope(
    task_text: str,
    allowed_files: Iterable[str],
    repo_root: Union[str, os.PathLike],
    *,
    git_cmd: str = "git",
    base_sha: Optional[str] = None,
    git_failed_code: int = 1,
) -> Optional[Tuple[str, int]]:
    """Return (message, exit_code) when intake should refuse a task, or None if in scope.

    ``git_failed_code`` lets a caller tell a failed git command from an input that can never pass.
    Unlisted companion tests never refuse; they are printed to stderr as an advisory.
    """
    try:
        result = check_scope(task_text, allowed_files, repo_root, git_cmd=git_cmd, base_sha=base_sha)
    except ValueError as exc:
        return f"scope check failed: {exc}", git_failed_code if isinstance(exc, GitCommandFailed) else 1
    not_parseable = [
        f"  not-parseable-test: {path}"
        for path in sorted(result.get("not_parseable_tests", []))
    ]
    companions = [
        f"  companion-test {mod}: {', '.join(files)}"
        for mod, files in sorted(result.get("companion_tests", {}).items())
    ]
    if companions:
        print("scope check advisory; unlisted companion tests (not refused):\n" + "\n".join(companions), file=sys.stderr)
    if result["ok"]:
        if not_parseable:
            print("scope check note; not-parseable tests:\n" + "\n".join(not_parseable), file=sys.stderr)
        return None
    lines = [f"  ref {ident}: {', '.join(files)}" for ident, files in sorted(result["outside"].items())]
    lines.extend(not_parseable)
    return "scope check refused task; outside references:\n" + "\n".join(lines), EXIT_OUTSIDE


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="workro.scopecheck")
    parser.add_argument("--task-file", required=True)
    parser.add_argument("--allowed-file", action="extend", nargs="+", default=[], dest="allowed_files")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base-sha", default=None, dest="base_sha")
    args = parser.parse_args(argv)
    try:
        with open(args.task_file, "r", encoding="utf-8") as fh:
            result = check_scope(fh.read(), args.allowed_files, args.repo, base_sha=args.base_sha)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"scopecheck: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK if result["ok"] else EXIT_OUTSIDE


if __name__ == "__main__":
    raise SystemExit(main())
