"""Pure, stateless helpers for VM writer verify suite commands and base tarballs.

Standalone stdlib-only module (Python 3.9+ compatible) with no ledger,
spec-file, or breaker side effects.
"""

from __future__ import annotations

from collections.abc import Sequence
import math
import os
import stat
import subprocess
import tempfile
from typing import Dict, List, Optional, Union

PathLikeStr = Union[str, os.PathLike]

DEFAULT_TARBALL_TIMEOUT_S: float = 60.0
MAX_TARBALL_TIMEOUT_S: float = 300.0

_GZIP_MAGIC = b"\x1f\x8b"
_SYS_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
_FAIL_FAST_GUARD = (
    '__workro_rc=$?; if [ "$__workro_rc" -ne 0 ]; then exit "$__workro_rc"; fi'
)
_GIT_ISOLATION_ENV: Dict[str, str] = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "LANG": "C",
    "LC_ALL": "C",
}


def _heredoc_delim(index: int, cmd: str) -> str:
    delim = f"__WORKRO_CMD_{index}__"
    while delim in cmd:
        delim += "_X"
    return delim


def build_vm_writer_suite_cmd(verify_commands: Sequence[str]) -> str:
    """Build one POSIX shell script running ``verify_commands`` in order, fail-fast.

    Each command stands on its own line so a trailing ``#`` shell comment cannot
    swallow later syntax, and the real non-zero exit code of the first failing
    command is preserved.
    """
    if isinstance(verify_commands, (str, bytes, bytearray)) or not isinstance(
        verify_commands, Sequence
    ):
        raise ValueError("verify_commands must be a non-empty sequence of strings")
    if len(verify_commands) == 0:
        raise ValueError("verify_commands must not be empty")

    validated: List[str] = []
    for index, cmd in enumerate(verify_commands):
        if not isinstance(cmd, str):
            raise ValueError(f"verify_commands[{index}] must be a str")
        if "\x00" in cmd:
            raise ValueError(f"verify_commands[{index}] must not contain NUL")
        if "\n" in cmd or "\r" in cmd:
            raise ValueError(f"verify_commands[{index}] must not contain a newline")
        if not cmd.strip():
            raise ValueError(f"verify_commands[{index}] must not be blank")
        validated.append(cmd)

    lines: List[str] = []
    for index, cmd in enumerate(validated):
        delim = _heredoc_delim(index, cmd)
        lines.append("__workro_cmd=''")
        lines.append(f"IFS= read -r __workro_cmd <<'{delim}'")
        lines.append(cmd)
        lines.append(delim)
        lines.append(_FAIL_FAST_GUARD)
        lines.append('/bin/sh -c -- "$__workro_cmd"')
        lines.append(_FAIL_FAST_GUARD)
    return "\n".join(lines) + "\n"


def _coerce_path_str(value: object) -> Optional[str]:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, os.PathLike):
        fspath = os.fspath(value)
        if not isinstance(fspath, str):
            return None
        raw = fspath
    else:
        return None
    if not raw or not raw.strip() or "\x00" in raw:
        return None
    return raw


def _path_segments(raw: str) -> List[str]:
    if os.altsep:
        raw = raw.replace(os.altsep, os.sep)
    return raw.split(os.sep)


def _has_parent_traversal(raw: str) -> bool:
    return ".." in _path_segments(raw)


def _has_disallowed_symlink(raw_dir: str) -> bool:
    """Return True if any component of ``raw_dir`` is a non-system symlink."""
    if os.path.isabs(raw_dir):
        cur = os.sep
    else:
        cwd = os.getcwd()
        if _has_disallowed_symlink(cwd):
            return True
        cur = cwd
    for seg in _path_segments(raw_dir):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return True
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            if cur not in _SYS_SYMLINKS or os.path.realpath(cur) != f"/private{cur}":
                return True
    return False


def _valid_pinned_base(pinned_base: object) -> bool:
    if not isinstance(pinned_base, str):
        return False
    if not pinned_base or pinned_base != pinned_base.strip():
        return False
    if pinned_base.startswith("-"):
        return False
    return not any(
        ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in pinned_base
    )


def _valid_timeout_s(timeout_s: object) -> bool:
    if type(timeout_s) not in (int, float):
        return False
    try:
        value = float(timeout_s)
    except OverflowError:
        return False
    return math.isfinite(value) and 0.0 < value <= MAX_TARBALL_TIMEOUT_S


def _resolve_commit(
    repo_real: str, pinned_base: str, git_env: Dict[str, str], timeout_s: float
) -> Optional[str]:
    """Resolve ``pinned_base`` to a full commit id, or ``None`` if it is not a commit."""
    argv = [
        "git",
        "--no-replace-objects",
        "-C",
        repo_real,
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{pinned_base}^{{commit}}",
    ]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    try:
        commit_id = proc.stdout.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if len(commit_id) not in (40, 64) or any(
        ch not in "0123456789abcdef" for ch in commit_id
    ):
        return None
    return commit_id


def build_vm_writer_tarball(
    base_repo: PathLikeStr,
    pinned_base: str,
    dest_tarball: PathLikeStr,
    *,
    timeout_s: float = DEFAULT_TARBALL_TIMEOUT_S,
) -> bool:
    """Archive ``pinned_base`` from ``base_repo`` into a gzip tarball at ``dest_tarball``.

    The pin is first resolved with ``git rev-parse --verify`` to a full commit
    id (trees, blobs and tags of non-commits are rejected), then that commit id
    is archived. Uses ``git`` with an argv list, ``shell=False``, and a bounded
    timeout. Returns ``False`` without raising when inputs are invalid, the
    commit is absent, or ``git`` fails, and never leaves a partial destination
    file on failure.
    """
    if not _valid_timeout_s(timeout_s) or not _valid_pinned_base(pinned_base):
        return False

    repo_raw = _coerce_path_str(base_repo)
    dest_raw = _coerce_path_str(dest_tarball)
    if repo_raw is None or dest_raw is None:
        return False
    if dest_raw.endswith(os.sep) or (os.altsep and dest_raw.endswith(os.altsep)):
        return False
    if _has_parent_traversal(dest_raw):
        return False

    try:
        repo_st = os.stat(repo_raw)
        if not stat.S_ISDIR(repo_st.st_mode):
            return False
        repo_real = os.path.realpath(repo_raw)
        if not os.path.samestat(repo_st, os.stat(repo_real)):
            return False

        dest_parent_raw, dest_name = os.path.split(dest_raw)
        if not dest_name or dest_name in (".", ".."):
            return False
        dest_parent_raw = dest_parent_raw or "."
        if _has_disallowed_symlink(dest_parent_raw):
            return False
        parent_st = os.stat(dest_parent_raw)
        if not stat.S_ISDIR(parent_st.st_mode):
            return False
        dest_parent = os.path.realpath(dest_parent_raw)
        if not os.path.samestat(parent_st, os.stat(dest_parent)):
            return False
        dest_path = os.path.join(dest_parent, dest_name)
        try:
            dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None and not stat.S_ISREG(dest_st.st_mode):
            return False
    except OSError:
        return False

    raw_path = os.environ.get("PATH") or os.defpath
    git_env: Dict[str, str] = {
        "PATH": raw_path if "\x00" not in raw_path else os.defpath,
        **_GIT_ISOLATION_ENV,
    }
    repo_parent = os.path.dirname(repo_real)
    if repo_parent and repo_parent != repo_real:
        git_env["GIT_CEILING_DIRECTORIES"] = repo_parent

    commit_id = _resolve_commit(repo_real, pinned_base, git_env, float(timeout_s))
    if commit_id is None:
        return False

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".workro-tar-",
            suffix=".tmp",
            dir=dest_parent,
        )
        os.close(fd)
        argv = [
            "git",
            "--no-replace-objects",
            "-C",
            repo_real,
            "archive",
            "--format=tar.gz",
            f"--output={tmp_path}",
            commit_id,
        ]
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=float(timeout_s),
        )
        if proc.returncode != 0 or not os.path.isfile(tmp_path):
            return False
        with open(tmp_path, "rb") as fh:
            if fh.read(2) != _GZIP_MAGIC:
                return False
        if _has_disallowed_symlink(dest_parent_raw):
            return False
        if not os.path.samestat(parent_st, os.stat(dest_parent)):
            return False
        try:
            final_dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            final_dest_st = None
        if final_dest_st is not None and not stat.S_ISREG(final_dest_st.st_mode):
            return False
        os.replace(tmp_path, dest_path)
        tmp_path = None
        return True
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
