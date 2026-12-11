"""Bind a receipt to the bytes of the repository's native agent instructions."""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple, Union

from .accept import _clean_git_env, _read_regular_bytes_nofollow


MAX_RULE_BYTES = 64 * 1024
RULES_UNREADABLE_REASON = "rules_file_unreadable"
RULES_MISMATCH_REASON = "rules_digest_mismatch"
RULES_UNVERIFIABLE_REMOTE_SELECTOR_REASON = "rules_digest_unverifiable_remote_selector"
REMOTE_WORKTREE_STALE_REASON = "remote_worktree_stale"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_HEX40_SHA = re.compile(r"\A[0-9a-f]{40}\Z")
_COMMIT_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def is_hex40_sha(value: Any) -> bool:
    """Return True iff value is a strict lowercase 40-hex commit SHA."""
    return isinstance(value, str) and bool(_HEX40_SHA.fullmatch(value))


def rules_digest(repo_root: Union[str, Path]) -> str:
    """Return the SHA-256 hex digest of the root AGENTS.md as stored on disk.

    Pass a canonical absolute repository root (e.g. ``Path.resolve()`` for a
    trusted checkout). Raise ValueError if the path or file is unsafe or unreadable.
    """
    try:
        root = os.fspath(repo_root)
    except TypeError as exc:
        raise ValueError("Repository root must be a path") from exc
    if not isinstance(root, str) or not os.path.isabs(root):
        raise ValueError("Repository root must be an absolute path")
    # CERT FIO02-C and Python os.path.realpath cover canonicalization. The
    # reader walks components using POSIX openat flags (Python os.open dir_fd),
    # following the Linux openat2 RESOLVE_NO_SYMLINKS / RESOLVE_BENEATH model.
    try:
        canonical = os.path.realpath(root)
    except OSError as exc:
        raise ValueError("Repository root could not be resolved") from exc
    if root != canonical:
        raise ValueError("Repository root must be a canonical path")

    data, error = _read_regular_bytes_nofollow(
        Path(root) / "AGENTS.md", max_bytes=MAX_RULE_BYTES, require_single_link=True,
    )
    if data is None:
        raise ValueError(f"Could not read repository AGENTS.md: {error}")
    return hashlib.sha256(data).hexdigest()


def verify_rules_digest(repo_root: Union[str, Path], digest: str) -> bool:
    """Check that a canonical SHA-256 hex digest matches the current AGENTS.md."""
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        return False
    try:
        current = rules_digest(repo_root)
    except ValueError:
        return False
    return hmac.compare_digest(current, digest)


def verify_checkout_rules(
    repo_root: Optional[Union[str, Path]],
    expected_digest: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Compute and optionally verify AGENTS.md digest for repo_root, failing closed.

    Returns ``(digest, None)`` on success or ``(None, fixed_reason_code)`` on failure.
    """
    if repo_root is None:
        return None, RULES_UNREADABLE_REASON
    try:
        current = rules_digest(repo_root)
    except ValueError:
        return None, RULES_UNREADABLE_REASON
    if expected_digest is not None:
        if not verify_rules_digest(repo_root, expected_digest):
            return None, RULES_MISMATCH_REASON
        return expected_digest, None
    return current, None


def verify_rules_bytes(
    data: Optional[bytes],
    expected_digest: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Hash raw AGENTS.md bytes and optionally compare against expected_digest fail-closed."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_RULE_BYTES:
        return None, RULES_UNREADABLE_REASON
    current = hashlib.sha256(data).hexdigest()
    if expected_digest is not None:
        if not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest) or not hmac.compare_digest(current, expected_digest):
            return None, RULES_MISMATCH_REASON
        return expected_digest, None
    return current, None


def _run_git_raw(
    argv: Sequence[str],
    *,
    runner: Optional[Callable[..., Any]] = None,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: float = 15.0,
) -> Tuple[Optional[int], Optional[bytes]]:
    eff_env = dict(_clean_git_env() if env is None else env)
    try:
        if runner is None:
            proc = subprocess.run(
                list(argv),
                cwd=cwd,
                env=eff_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
            return proc.returncode, proc.stdout
        raw = runner(list(argv), cwd=cwd, env=eff_env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired, Exception):
        return None, None
    if hasattr(raw, "returncode") and hasattr(raw, "stdout"):
        rc, out = raw.returncode, raw.stdout
    elif isinstance(raw, tuple) and len(raw) >= 2:
        rc, out = raw[0], raw[1]
    else:
        return None, None
    if type(rc) is not int:
        return None, None
    if isinstance(out, (bytes, bytearray)):
        return rc, bytes(out)
    if isinstance(out, str):
        if "\ufffd" in out:
            return None, None
        return rc, out.encode("utf-8")
    return None, None


def verify_git_commit_rules(
    repo_dir: Optional[Union[str, Path]],
    commit_sha: Optional[str],
    expected_digest: Optional[str] = None,
    *,
    runner: Optional[Callable[..., Any]] = None,
    git_cmd: str = "git",
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout: float = 15.0,
) -> Tuple[Optional[str], Optional[str]]:
    """Read and verify committed AGENTS.md from an immutable git commit via git show."""
    if repo_dir is None or not isinstance(commit_sha, str) or not _COMMIT_SHA.fullmatch(commit_sha) or not commit_sha.strip("0"):
        return None, RULES_UNREADABLE_REASON
    try:
        repo_str = os.fspath(repo_dir)
    except TypeError:
        return None, RULES_UNREADABLE_REASON
    if not isinstance(repo_str, str) or not repo_str:
        return None, RULES_UNREADABLE_REASON
    prefix = [git_cmd, "-C", repo_str, "-c", f"core.hooksPath={os.devnull}"]
    rc, ls_raw = _run_git_raw([*prefix, "ls-tree", commit_sha, "--", "AGENTS.md"], runner=runner, cwd=cwd, env=env, timeout=timeout)
    if rc != 0 or ls_raw is None:
        return None, RULES_UNREADABLE_REASON
    try:
        ls_text = ls_raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, RULES_UNREADABLE_REASON
    lines = [ln for ln in ls_text.splitlines() if ln]
    if len(lines) != 1 or "\t" not in lines[0]:
        return None, RULES_UNREADABLE_REASON
    meta, name = lines[0].split("\t", 1)
    parts = meta.split()
    if name != "AGENTS.md" or len(parts) != 3 or parts[0] not in ("100644", "100755") or parts[1] != "blob":
        return None, RULES_UNREADABLE_REASON
    obj_spec = f"{commit_sha}:AGENTS.md"
    rc_sz, sz_raw = _run_git_raw([*prefix, "cat-file", "-s", obj_spec], runner=runner, cwd=cwd, env=env, timeout=timeout)
    if rc_sz != 0 or sz_raw is None:
        return None, RULES_UNREADABLE_REASON
    try:
        sz_text = sz_raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None, RULES_UNREADABLE_REASON
    if not sz_text.isdigit() or int(sz_text) > MAX_RULE_BYTES:
        return None, RULES_UNREADABLE_REASON
    rc_show, blob_raw = _run_git_raw([*prefix, "show", obj_spec], runner=runner, cwd=cwd, env=env, timeout=timeout)
    if rc_show != 0 or blob_raw is None:
        return None, RULES_UNREADABLE_REASON
    return verify_rules_bytes(blob_raw, expected_digest)


def remote_worktree_rules_shell_check(base_sha: Optional[str] = None) -> str:
    """Return a POSIX shell snippet that hashes a bounded non-symlink AGENTS.md in $PWD.

    When ``base_sha`` is provided, it must match a strict 40-hex commit SHA; the
    snippet checks ``git cat-file -e <sha>^{commit}`` (exit 43 if absent) and
    hashes ``git show <sha>:AGENTS.md`` read-only without modifying the worktree
    (exit 42 if missing, non-blob, oversized, or unhashable).
    """
    if base_sha is None:
        return (
            "[ -f AGENTS.md ] && [ ! -L AGENTS.md ] || exit 42; "
            "sz=$(wc -c < AGENTS.md 2>/dev/null | tr -d ' \\t\\r\\n') || exit 42; "
            'case "$sz" in ""|*[!0-9]*) exit 42;; esac; '
            f'[ "$sz" -le {MAX_RULE_BYTES} ] || exit 42; '
            "if command -v sha256sum >/dev/null 2>&1; then d=$(sha256sum < AGENTS.md | awk '{print $1}'); "
            "elif command -v shasum >/dev/null 2>&1; then d=$(shasum -a 256 < AGENTS.md | awk '{print $1}'); "
            "elif command -v python3 >/dev/null 2>&1; then "
            "d=$(python3 -c 'import hashlib,sys;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())' < AGENTS.md); "
            "else exit 42; fi; "
            'printf "rules_digest=%s\\n" "$d"'
        )
    if not is_hex40_sha(base_sha):
        raise ValueError("base_sha must be a strict 40-hex commit SHA")
    q_sha = shlex.quote(base_sha)
    q_commit = shlex.quote(f"{base_sha}^{{commit}}")
    q_spec = shlex.quote(f"{base_sha}:AGENTS.md")
    return (
        f"GIT_NO_LAZY_FETCH=1 git cat-file -e {q_commit} 2>/dev/null || exit 43; "
        f"mode=$(GIT_NO_LAZY_FETCH=1 git ls-tree {q_sha} -- AGENTS.md 2>/dev/null | awk 'NR==1 && NF==4 && $2==\"blob\" && $4==\"AGENTS.md\" {{print $1}} END{{if(NR!=1) exit 1}}') || exit 42; "
        'case "$mode" in 100644|100755) ;; *) exit 42;; esac; '
        f"sz=$(GIT_NO_LAZY_FETCH=1 git cat-file -s {q_spec} 2>/dev/null | tr -d ' \\t\\r\\n') || exit 42; "
        'case "$sz" in ""|*[!0-9]*) exit 42;; esac; '
        f'[ "$sz" -le {MAX_RULE_BYTES} ] || exit 42; '
        f'out=$({{ {{ GIT_NO_LAZY_FETCH=1 git show {q_spec} 2>/dev/null; printf "show_rc=%s\\n" $? >&3; }} | {{ '
        "if command -v sha256sum >/dev/null 2>&1; then d=$(sha256sum | awk '{print $1}') || exit 42; "
        "elif command -v shasum >/dev/null 2>&1; then d=$(shasum -a 256 | awk '{print $1}') || exit 42; "
        "elif command -v python3 >/dev/null 2>&1; then d=$(python3 -c 'import hashlib,sys;print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())') || exit 42; "
        "else exit 42; fi; "
        'printf "rules_digest=%s\\n" "$d"; } } 3>&1) || exit 42; '
        'show_rc=$(printf "%s\\n" "$out" | awk -F= \'$1=="show_rc"{print $2}\'); '
        '[ "$show_rc" = "0" ] || exit 42; '
        'd=$(printf "%s\\n" "$out" | awk -F= \'$1=="rules_digest"{print $2}\'); '
        '[ -n "$d" ] || exit 42; '
        'printf "rules_digest=%s\\n" "$d"'
    )


def parse_remote_preflight_digest(
    stdout: str,
    expected_digest: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Parse ``rules_digest=<sha256>`` emitted by remote preflight and compare fail-closed."""
    found: Optional[str] = None
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if line.startswith("rules_digest="):
            cand = line[len("rules_digest="):]
            if not _DIGEST.fullmatch(cand) or found is not None:
                return None, RULES_UNREADABLE_REASON
            found = cand
    if found is None:
        return None, RULES_UNREADABLE_REASON
    if expected_digest is not None:
        if not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest) or not hmac.compare_digest(found, expected_digest):
            return None, RULES_MISMATCH_REASON
        return expected_digest, None
    return found, None
