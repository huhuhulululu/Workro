"""Prepare and verify a clean detached engine checkout of the last-deployed commit.

Replaces hand-made per-commit engine checkouts, manual vendor env sourcing, and
manual ``WORKRO_CAPACITY_SCRIPT`` exports in operator launch sessions.

Imports only read helpers from :mod:`workro.engine_pin`; ``engine_pin.py``
remains unchanged. Environment-file values are credential-adjacent and are
never printed, logged, or included in return summaries or refusal details.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

from .engine_pin import (
    EngineStartRefused,
    deploy_root,
    is_release_tree,
    read_pointer,
    tree_commit,
    tree_dirty,
)

_MAX_CONFIG_BYTES = 65536
_GIT_ENV_DROP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
)
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_UNQUOTED_BAD_RE = re.compile(r"[\s\"'`$;&|<>()\\~]")
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class EngineCheckoutRefused(EngineStartRefused):
    """Named refusal raised when preparing or verifying an engine checkout fails."""


@dataclass(frozen=True)
class EngineCheckout:
    """Verified detached engine checkout and config-declared launch paths.

    Stores only paths and commit metadata—never environment-file values.
    """

    checkout: Path
    commit: str
    deploy_root: Path
    vendor_env_file: Path
    capacity_script: Path
    reused: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "checkout": str(self.checkout),
            "commit": self.commit,
            "deploy_root": str(self.deploy_root),
            "vendor_env_file": str(self.vendor_env_file),
            "capacity_script": str(self.capacity_script),
            "reused": self.reused,
        }


def _refuse(reason: str, detail: str) -> None:
    raise EngineCheckoutRefused(reason, detail)


def _within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _paths_overlap(first: Path, second: Path) -> bool:
    return _within(first, second) or _within(second, first)


def _read_regular_file(
    path: Path,
    label: str,
    reason: str,
    *,
    max_bytes: int = _MAX_CONFIG_BYTES,
) -> str | None:
    """Read a regular UTF-8 file without following a final symlink. Missing returns None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        if exc.errno == errno.ELOOP:
            _refuse(reason, f"{label} must not be a symlink")
        _refuse(reason, f"{label} unreadable ({exc.strerror})")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            _refuse(reason, f"{label} is not a regular file")
        data = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        _refuse(reason, f"{label} exceeds {max_bytes} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        _refuse(reason, f"{label} is not valid UTF-8")


def _read_json_object(path: Path, label: str, reason: str) -> dict[str, object] | None:
    text = _read_regular_file(path, label, reason)
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        _refuse(reason, f"{label} is not valid JSON")
    if not isinstance(doc, dict):
        _refuse(reason, f"{label} must be a JSON object")
    return doc


def _resolve_config_dir(
    config_dir: str | os.PathLike[str] | None,
    environ: Mapping[str, str],
) -> Path:
    if config_dir is not None:
        raw = os.fspath(config_dir)
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            _refuse("engine_deploy_config_invalid", "config_dir must be a non-empty path")
        return Path(raw.strip()).expanduser()
    env_raw = environ.get("WORKRO_CONFIG_DIR")
    if isinstance(env_raw, str) and env_raw.strip():
        if "\x00" in env_raw:
            _refuse("engine_deploy_config_invalid", "WORKRO_CONFIG_DIR must not contain NUL")
        return Path(env_raw.strip()).expanduser()
    home = environ.get("HOME")
    if isinstance(home, str) and home and os.path.isabs(home) and "\x00" not in home:
        return Path(home) / ".config" / "workro"
    _refuse(
        "engine_config_dir_missing",
        "config directory is unset; pass config_dir or set WORKRO_CONFIG_DIR",
    )


def _validate_abs_path_str(value: object, label: str, reason: str) -> Path:
    if not isinstance(value, str) or not value or value != value.strip():
        _refuse(reason, f"{label} must be a non-empty path string without outer whitespace")
    if "\x00" in value or "\n" in value or "\r" in value:
        _refuse(reason, f"{label} contains forbidden control characters")
    if not os.path.isabs(value):
        _refuse(reason, f"{label} must be an absolute path")
    candidate = Path(value)
    if ".." in candidate.parts:
        _refuse(reason, f"{label} must not contain parent-directory traversal")
    return candidate


def _validate_vendor_env_file(raw: object) -> Path:
    path = _validate_abs_path_str(raw, "vendor_env_file", "engine_vendor_env_invalid")
    text = _read_regular_file(path, "vendor_env_file", "engine_vendor_env_invalid")
    if text is None:
        _refuse("engine_vendor_env_invalid", "vendor_env_file does not exist")
    return Path(os.path.realpath(path))


def _validate_capacity_script(raw: object) -> Path:
    path = _validate_abs_path_str(raw, "capacity_script", "engine_capacity_script_invalid")
    try:
        st = os.stat(path)
    except OSError:
        _refuse("engine_capacity_script_invalid", "capacity_script does not exist or cannot be stat'd")
    if not stat.S_ISREG(st.st_mode):
        _refuse("engine_capacity_script_invalid", "capacity_script must be a regular file")
    if not (st.st_mode & 0o111) or not os.access(path, os.X_OK):
        _refuse("engine_capacity_script_not_executable", "capacity_script is not executable")
    return Path(os.path.realpath(path))


def _parse_env_value(raw_val: str, lineno: int) -> str:
    val = raw_val.rstrip()
    if not val:
        return ""
    if val[0].isspace():
        if val.lstrip().startswith("#"):
            return ""
        _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: invalid unquoted value")
    if val[0] == "'":
        end = val.find("'", 1)
        if end == -1:
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: unterminated single quote")
        inner = val[1:end]
        if "$" in inner:
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: dollar_forbidden")
        if "\\" in inner:
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: backslash_forbidden")
        tail = val[end + 1 :]
        if tail and (not tail[0].isspace() or not tail.lstrip().startswith("#")):
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: trailing tokens after quote")
        return inner
    if val[0] == '"':
        end = -1
        for i in range(1, len(val)):
            ch = val[i]
            if ch == "\\":
                _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: backslash_forbidden")
            if ch == "$":
                _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: dollar_forbidden")
            if ch == "`":
                _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: command substitution forbidden")
            if ch == '"':
                end = i
                break
        if end == -1:
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: unterminated double quote")
        tail = val[end + 1 :]
        if tail and (not tail[0].isspace() or not tail.lstrip().startswith("#")):
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: trailing tokens after quote")
        return val[1:end]
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1].isspace():
            val = val[:idx].rstrip()
            break
    if "$" in val:
        _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: dollar_forbidden")
    if "\\" in val:
        _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: backslash_forbidden")
    if "~" in val:
        _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: tilde_forbidden")
    if _UNQUOTED_BAD_RE.search(val):
        _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: invalid unquoted value")
    return val


def load_vendor_env(vendor_env_file: str | os.PathLike[str]) -> dict[str, str]:
    """Parse KEY=VALUE assignments from a validated vendor env file into memory.

    Never includes file contents or values in exceptions.
    """
    path = _validate_abs_path_str(os.fspath(vendor_env_file), "vendor_env_file", "engine_vendor_env_invalid")
    text = _read_regular_file(path, "vendor_env_file", "engine_vendor_env_invalid")
    if text is None:
        _refuse("engine_vendor_env_invalid", "vendor_env_file does not exist")
    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and len(line) > 6 and line[6].isspace():
            line = line[6:].lstrip()
        if "=" not in line:
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: invalid assignment")
        key, _, raw_val = line.partition("=")
        if not _ENV_KEY_RE.fullmatch(key):
            _refuse("engine_vendor_env_invalid", f"vendor_env_file line {lineno}: invalid variable name")
        parsed[key] = _parse_env_value(raw_val, lineno)
    return parsed


def build_launch_env(
    info: EngineCheckout,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a child-process environment with vendor env and WORKRO_CAPACITY_SCRIPT loaded."""
    env = dict(os.environ if base_env is None else base_env)
    env.update(load_vendor_env(info.vendor_env_file))
    env["WORKRO_CAPACITY_SCRIPT"] = str(info.capacity_script)
    return env


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    env.pop("SSH_ASKPASS", None)
    env.pop("DISPLAY", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["SSH_ASKPASS_REQUIRE"] = "never"
    return env


def _git(root: Path | None, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if root is not None:
        cmd.extend(["-C", str(root)])
    cmd.extend(["-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}", *args])
    # Detach from the controlling terminal so neither git nor an ssh child can prompt on /dev/tty.
    with subprocess.Popen(
        cmd,
        env=_git_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _is_detached_head(checkout: Path) -> bool:
    try:
        res = _git(checkout, "symbolic-ref", "-q", "HEAD", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode != 0


def _verify_checkout(target: Path, pointer: str, droot: Path, *, expected_label: str = "last-deployed") -> Path:
    try:
        st = os.lstat(target)
    except OSError as exc:
        _refuse("engine_checkout_invalid", f"checkout path unavailable ({exc.strerror})")
    if stat.S_ISLNK(st.st_mode):
        _refuse("engine_checkout_invalid", "checkout path must not be a symlink")
    if not stat.S_ISDIR(st.st_mode):
        _refuse("engine_checkout_invalid", "checkout path must be a directory")
    real_target = Path(os.path.realpath(target))
    if is_release_tree(real_target, droot):
        _refuse("engine_release_directory", "engine checkout must never be the deploy release directory")
    commit = tree_commit(real_target)
    if commit is None:
        _refuse("engine_not_git_checkout", "existing checkout directory is not the top of a git checkout")
    if commit != pointer:
        _refuse(
            "engine_checkout_head_moved",
            f"checkout HEAD is {commit}, expected {expected_label} {pointer}; refusing to repair",
        )
    if not _is_detached_head(real_target):
        _refuse(
            "engine_checkout_not_detached",
            "existing checkout HEAD is attached to a branch instead of detached; refusing to repair",
        )
    dirty = tree_dirty(real_target)
    if dirty is not None:
        _refuse(
            "engine_checkout_dirty",
            f"existing checkout is dirty ({dirty}); refusing to repair",
        )
    return real_target


def _load_config_paths(
    cfg_dir: Path,
    caller_repo_path: str | os.PathLike[str] | None,
    caller_checkout_root: str | os.PathLike[str] | None,
    droot: Path,
    *,
    deploy_doc: dict[str, object] | None = None,
) -> tuple[Path, Path, Path | None, Path]:
    if deploy_doc is None:
        deploy_doc = _read_json_object(cfg_dir / "deploy.json", "deploy.json", "engine_deploy_config_invalid")
    if deploy_doc is None or "vendor_env_file" not in deploy_doc:
        _refuse("engine_vendor_env_missing", "deploy.json must define vendor_env_file")
    vendor_env_file = _validate_vendor_env_file(deploy_doc["vendor_env_file"])

    local_exec_loaded = False
    local_exec_doc: dict[str, object] | None = None

    def get_local_exec() -> dict[str, object] | None:
        nonlocal local_exec_loaded, local_exec_doc
        if not local_exec_loaded:
            local_exec_doc = _read_json_object(
                cfg_dir / "local-exec.json",
                "local-exec.json",
                "engine_deploy_config_invalid",
            )
            local_exec_loaded = True
        return local_exec_doc

    if "capacity_script" in deploy_doc:
        capacity_raw: object = deploy_doc["capacity_script"]
    else:
        exec_doc = get_local_exec()
        entries = exec_doc.get("entries") if exec_doc is not None else None
        if entries is not None and not isinstance(entries, dict):
            _refuse("engine_deploy_config_invalid", "local-exec.json entries must be a JSON object")
        if not isinstance(entries, dict) or "capacity_script" not in entries:
            _refuse(
                "engine_capacity_script_missing",
                "deploy.json capacity_script or local-exec.json entries.capacity_script is required",
            )
        capacity_raw = entries["capacity_script"]
    capacity_script = _validate_capacity_script(capacity_raw)

    repo_path: Path | None = None
    if caller_repo_path is not None:
        repo_path = _validate_abs_path_str(os.fspath(caller_repo_path), "repo_path", "engine_repo_unavailable")
    elif "engine_repo" in deploy_doc:
        repo_path = _validate_abs_path_str(deploy_doc["engine_repo"], "engine_repo", "engine_repo_unavailable")
    elif isinstance(deploy_doc.get("repo"), str):
        exec_doc = get_local_exec()
        repos = exec_doc.get("repos") if exec_doc is not None else None
        if repos is not None and not isinstance(repos, dict):
            _refuse("engine_deploy_config_invalid", "local-exec.json repos must be a JSON object")
        if isinstance(repos, dict) and deploy_doc["repo"] in repos:
            repo_path = _validate_abs_path_str(repos[deploy_doc["repo"]], "repos[repo]", "engine_repo_unavailable")

    if caller_checkout_root is not None:
        checkout_base = _validate_abs_path_str(
            os.fspath(caller_checkout_root), "checkout_root", "engine_checkout_invalid"
        )
    elif "checkout_root" in deploy_doc:
        checkout_base = _validate_abs_path_str(
            deploy_doc["checkout_root"], "checkout_root", "engine_checkout_invalid"
        )
    else:
        checkout_base = droot / "checkouts"

    return vendor_env_file, capacity_script, repo_path, checkout_base


def _validate_source_repo(repo_path: Path | None, droot: Path, target: Path) -> Path:
    if repo_path is None:
        _refuse("engine_repo_missing", "source repository path must be passed or configured in deploy.json")
    try:
        st = os.stat(repo_path)
    except OSError as exc:
        _refuse("engine_repo_unavailable", f"source repository unavailable ({exc.strerror})")
    if not stat.S_ISDIR(st.st_mode):
        _refuse("engine_repo_unavailable", "source repository must be a directory")
    real_repo = Path(os.path.realpath(repo_path))
    if is_release_tree(real_repo, droot):
        _refuse("engine_release_directory", "source repository must not be the deploy release directory")
    if _paths_overlap(target, real_repo):
        _refuse("engine_checkout_invalid", "checkout path must not overlap source repository")
    try:
        probe = _git(real_repo, "rev-parse", "--git-dir", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        _refuse("engine_repo_unavailable", f"git rev-parse failed ({type(exc).__name__})")
    if probe.returncode != 0:
        _refuse("engine_repo_unavailable", "source repository is not a git repository")
    return real_repo


def _resolve_candidate_realpath(path: Path) -> Path:
    """Resolve existing ancestor symlinks without creating any directory."""
    missing: list[str] = []
    cur = path
    while not os.path.lexists(cur):
        parent = cur.parent
        if parent == cur:
            break
        missing.append(cur.name)
        cur = parent
    base = Path(os.path.realpath(cur))
    for part in reversed(missing):
        base = base / part
    return base


def _ensure_checkout_base(checkout_base: Path, droot: Path) -> Path:
    if is_release_tree(checkout_base, droot) or is_release_tree(_resolve_candidate_realpath(checkout_base), droot):
        _refuse("engine_release_directory", "checkout_root must never be inside the deploy release directory")
    try:
        st = os.lstat(checkout_base)
    except FileNotFoundError:
        try:
            checkout_base.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = os.lstat(checkout_base)
        except OSError as exc:
            _refuse("engine_checkout_invalid", f"cannot create checkout_root ({exc.strerror})")
    except OSError as exc:
        _refuse("engine_checkout_invalid", f"checkout_root unavailable ({exc.strerror})")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        _refuse("engine_checkout_invalid", "checkout_root must be a real directory")
    real_base = Path(os.path.realpath(checkout_base))
    if is_release_tree(real_base, droot):
        _refuse("engine_release_directory", "checkout_root must never be inside the deploy release directory")
    return real_base


def _create_detached_checkout(
    source_repo: Path,
    pointer: str,
    checkout_base: Path,
    target: Path,
    droot: Path,
    *,
    expected_label: str = "last-deployed",
) -> Path:
    try:
        has_commit = _git(source_repo, "cat-file", "-e", f"{pointer}^{{commit}}", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        _refuse("engine_commit_not_found", f"git cat-file failed ({type(exc).__name__})")
    if has_commit.returncode != 0:
        try:
            # Without a configured URL, Git can interpret "origin" as a relative path.
            origin = _git(source_repo, "config", "--get", "remote.origin.url", timeout=30)
            if origin.returncode != 0 or not origin.stdout.strip():
                _refuse("engine_commit_not_found", "git fetch from origin failed")
            fetched = _git(
                source_repo,
                "-c",
                "remote.origin.followRemoteHEAD=never",
                "fetch",
                "-q",
                "--no-tags",
                "--no-write-fetch-head",
                "--no-auto-maintenance",
                "--no-auto-gc",
                "--no-prune",
                "--no-recurse-submodules",
                "--no-write-commit-graph",
                "--refmap=",
                "--",
                "origin",
                "refs/heads/main:",
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _refuse("engine_commit_not_found", f"git fetch failed ({type(exc).__name__})")
        if fetched.returncode != 0:
            _refuse("engine_commit_not_found", "git fetch from origin failed")
        try:
            has_commit = _git(source_repo, "cat-file", "-e", f"{pointer}^{{commit}}", timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            _refuse("engine_commit_not_found", f"git cat-file failed ({type(exc).__name__})")
        if has_commit.returncode != 0:
            _refuse("engine_commit_not_found", f"{expected_label} commit {pointer} not found in source repository")

    stage = Path(tempfile.mkdtemp(prefix=f".stage-{pointer[:12]}-", dir=checkout_base))
    try:
        staged_tree = stage / pointer
        try:
            cloned = _git(None, "clone", "-q", "--no-checkout", "--no-hardlinks", "--no-tags", "--",
                          str(source_repo), str(staged_tree))
        except (OSError, subprocess.SubprocessError) as exc:
            _refuse("engine_checkout_create_failed", f"git clone failed ({type(exc).__name__})")
        if cloned.returncode != 0:
            _refuse("engine_checkout_create_failed", "git clone from source repository failed")
        try:
            checked_out = _git(staged_tree, "checkout", "-q", "--detach", pointer)
        except (OSError, subprocess.SubprocessError) as exc:
            _refuse("engine_checkout_create_failed", f"git checkout failed ({type(exc).__name__})")
        if checked_out.returncode != 0:
            _refuse("engine_checkout_create_failed", f"git checkout --detach {pointer} failed")
        _verify_checkout(staged_tree, pointer, droot, expected_label=expected_label)
        try:
            os.rename(staged_tree, target)
        except OSError as exc:
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                return _verify_checkout(target, pointer, droot, expected_label=expected_label)
            _refuse("engine_checkout_create_failed", f"failed to publish checkout ({exc.strerror})")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return _verify_checkout(target, pointer, droot, expected_label=expected_label)


def _resolve_launch_config(config_dir, repo_path, checkout_root, environ, *, need_pointer: bool = True):
    env = os.environ if environ is None else environ
    cfg_dir = _resolve_config_dir(config_dir, env)
    deploy_doc = _read_json_object(cfg_dir / "deploy.json", "deploy.json", "engine_deploy_config_invalid")
    if deploy_doc is None or "vendor_env_file" not in deploy_doc:
        _refuse("engine_vendor_env_missing", "deploy.json must define vendor_env_file")
    try:
        droot = deploy_root(cfg_dir, env)
        if droot is None:
            _refuse("engine_deploy_root_unset", "deploy root is unset; set WORKRO_DEPLOY_ROOT or deploy.json deploy_root")
        pointer = read_pointer(droot) if need_pointer else None
    except EngineStartRefused as exc:
        _refuse(exc.reason, exc.detail)
    if need_pointer and pointer is None:
        _refuse("engine_pointer_missing", "last-deployed pointer is missing")
    return droot, pointer, *_load_config_paths(cfg_dir, repo_path, checkout_root, droot, deploy_doc=deploy_doc)


def prepare_engine_checkout(
    *,
    config_dir: str | os.PathLike[str] | None = None,
    repo_path: str | os.PathLike[str] | None = None,
    checkout_root: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
    commit: str | None = None,
    allow_create: bool = True,
) -> EngineCheckout:
    """Create or reuse one verified clean detached checkout of an engine commit.

    When ``commit`` is omitted, follows the last-deployed pointer. When ``commit``
    is passed, verifies or creates the detached checkout for that exact commit, or
    refuses with ``engine_pinned_checkout_missing`` when ``allow_create`` is false
    and the checkout directory is absent.

    Any cleanup has to keep every commit named by an unfinished go journal or by a
    ``runs/<id>/engine.json``.
    """
    if commit is not None:
        if not isinstance(commit, str):
            _refuse("engine_pin_invalid", "commit must name a full commit sha")
        target_commit = commit.strip().lower()
        if not _SHA_RE.fullmatch(target_commit):
            _refuse("engine_pin_invalid", "commit must name a full commit sha")
        expected_label = "pinned commit"
    else:
        target_commit = None
        expected_label = "last-deployed"

    droot, pointer, vendor_env_file, capacity_script, resolved_repo, raw_checkout_base = _resolve_launch_config(
        config_dir, repo_path, checkout_root, environ, need_pointer=target_commit is None
    )
    wanted = target_commit if target_commit is not None else pointer
    assert wanted is not None

    if not allow_create:
        if is_release_tree(raw_checkout_base, droot) or is_release_tree(_resolve_candidate_realpath(raw_checkout_base), droot):
            _refuse("engine_release_directory", "checkout_root must never be inside the deploy release directory")
        if not os.path.lexists(raw_checkout_base):
            _refuse("engine_pinned_checkout_missing", f"pinned engine checkout for commit {wanted} is missing")

    real_base = _ensure_checkout_base(raw_checkout_base, droot)
    target = real_base / wanted
    if is_release_tree(target, droot):
        _refuse("engine_release_directory", "engine checkout must never be the deploy release directory")

    lock_path = real_base / ".engine-checkout.lock"
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        _refuse("engine_checkout_invalid", f"cannot open checkout lock ({exc.strerror})")
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            _refuse("engine_checkout_invalid", "checkout lock path must be a regular file")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if os.path.lexists(target):
            if resolved_repo is not None:
                candidate_repo = _resolve_candidate_realpath(resolved_repo)
                if is_release_tree(candidate_repo, droot):
                    _refuse("engine_release_directory", "source repository must not be the deploy release directory")
                if _paths_overlap(target, candidate_repo):
                    _refuse("engine_checkout_invalid", "checkout path must not overlap source repository")
            verified = _verify_checkout(target, wanted, droot, expected_label=expected_label)
            return EngineCheckout(
                checkout=verified,
                commit=wanted,
                deploy_root=droot,
                vendor_env_file=vendor_env_file,
                capacity_script=capacity_script,
                reused=True,
            )
        if not allow_create:
            _refuse("engine_pinned_checkout_missing", f"pinned engine checkout for commit {wanted} is missing at {target}")
        source_repo = _validate_source_repo(resolved_repo, droot, target)
        verified = _create_detached_checkout(source_repo, wanted, real_base, target, droot, expected_label=expected_label)
        return EngineCheckout(
            checkout=verified,
            commit=wanted,
            deploy_root=droot,
            vendor_env_file=vendor_env_file,
            capacity_script=capacity_script,
            reused=False,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def check_launch_config(*, config_dir=None, repo_path=None, checkout_root=None, environ=None) -> None:
    """Validate deploy config, paths, and vendor env file without creating a checkout."""
    droot, pointer, vendor_env_file, _, resolved_repo, raw_base = _resolve_launch_config(config_dir, repo_path, checkout_root, environ)
    load_vendor_env(vendor_env_file)
    base = _resolve_candidate_realpath(raw_base)
    target = base / pointer
    if is_release_tree(raw_base, droot) or is_release_tree(base, droot) or is_release_tree(target, droot):
        _refuse("engine_release_directory", "checkout_root must never be inside the deploy release directory")
    if os.path.lexists(raw_base):
        st = os.lstat(raw_base)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            _refuse("engine_checkout_invalid", "checkout_root must be a real directory")
    if os.path.lexists(target): _verify_checkout(target, pointer, droot)
    else: _validate_source_repo(resolved_repo, droot, target)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m workro.engine_checkout",
        description="Create or reuse a clean detached checkout of the last-deployed engine commit.",
    )
    parser.add_argument("--config-dir", default=None, help="Operator config directory (default: WORKRO_CONFIG_DIR)")
    parser.add_argument("--repo-path", default=None, help="Source git repository containing the deployed commit")
    parser.add_argument("--checkout-root", default=None, help="Parent directory for per-commit detached checkouts")
    parser.add_argument(
        "--exec",
        dest="exec_mode",
        action="store_true",
        help="Run a command in the verified checkout with vendor env and WORKRO_CAPACITY_SCRIPT loaded",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Command to execute when --exec is given")
    return parser


def main(argv: list[str] | None = None, *, environ: Mapping[str, str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not args.exec_mode and cmd:
        print("engine_checkout: engine_cli_usage: unexpected positional arguments without --exec", file=sys.stderr)
        return 2
    if args.exec_mode and not cmd:
        print("engine_checkout: engine_exec_command_missing: --exec requires a command after --", file=sys.stderr)
        return 2

    env = os.environ if environ is None else environ
    try:
        info = prepare_engine_checkout(
            config_dir=args.config_dir,
            repo_path=args.repo_path,
            checkout_root=args.checkout_root,
            environ=env,
        )
        if not args.exec_mode:
            print(json.dumps(info.to_dict(), sort_keys=True))
            return 0
        launch_env = build_launch_env(info, env)
        if args.config_dir is not None:
            launch_env["WORKRO_CONFIG_DIR"] = str(_resolve_config_dir(args.config_dir, env))
    except EngineCheckoutRefused as exc:
        print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
        return 1

    exe = cmd[0]
    if not os.path.isabs(exe) and ("/" in exe or os.sep in exe):
        cmd[0] = str(info.checkout / exe)
    try:
        completed = subprocess.run(cmd, cwd=str(info.checkout), env=launch_env, check=False)
    except OSError as exc:
        print(f"engine_checkout: engine_exec_failed: {exc.strerror}", file=sys.stderr)
        return 1
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
