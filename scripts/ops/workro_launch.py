#!/usr/bin/env python3
"""Per-run engine version pinning launcher and unused-engine cleanup.

Pins each Workro run to an immutable, read-only copy of the last cleanly
deployed release under <DEST_ROOT>/engines/<commit>/ before exec'ing its
bin/workro-run driver.

Subcommands:
  launch (default): acquire <DEST_ROOT>/.deploy-lock, read last-deployed,
      materialize <DEST_ROOT>/engines/<commit> if absent (after verifying
      <DEST_ROOT>/release against last-deployed via the installed read-only
      <DEST_ROOT>/scripts/drift-check.sh), record its SHA-256 tree hash beside
      it (<commit>.sha256), verify the directory against its recorded tree hash,
      hold an inherited fcntl shared lock (<commit>.lock), write engine.json
      into the run's state dir, and exec <engine_dir>/bin/workro-run.
  cleanup: take a non-blocking fcntl exclusive lock per engine directory and
      remove only lockable engine directories that are not last-deployed.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional, Sequence, Tuple

sys.dont_write_bytecode = True

EXIT_USAGE = 2
EXIT_REFUSE = 3

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
SHA_LOWER_RE = re.compile(r"^[0-9a-f]{40}$")
HASH64_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
DEPLOY_LOCK_POLL_S = 0.05
DEFAULT_DEPLOY_LOCK_TIMEOUT_S = 30.0
DRIFT_CHECK_TIMEOUT_S = 120
GIT_TIMEOUT_S = 30
CHUNK_SIZE = 65536
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class LaunchError(Exception):
    """Fail-closed error carrying a machine-readable reason code and exit code."""

    def __init__(self, reason: str, detail: str, code: int = EXIT_REFUSE) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.code = code


def engine_dir_path(dest_root: str, commit: str) -> str:
    return os.path.join(dest_root, "engines", commit)


def engine_hash_path(dest_root: str, commit: str) -> str:
    return os.path.join(dest_root, "engines", f"{commit}.sha256")


def engine_lock_path(dest_root: str, commit: str) -> str:
    return os.path.join(dest_root, "engines", f"{commit}.lock")


def _clean_git_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
    env.pop("WF_DEPLOY_MAIN_ROOT", None)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    if extra:
        env.update(extra)
    return env


def _run_git(repo_dir: str, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", repo_dir, *args],
            env=_clean_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchError("git_failed", f"git {' '.join(args)} failed: {exc}") from exc


def _require_private_dir(path: str, label: str, reason: str) -> os.stat_result:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise LaunchError(reason, f"cannot stat {label} ({path}): {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise LaunchError(reason, f"{label} must be a real directory (not a symlink): {path}")
    if st.st_uid != os.getuid():
        raise LaunchError(reason, f"{label} owner does not match current user: {path}")
    if st.st_mode & 0o022:
        raise LaunchError(reason, f"{label} must not be group/other writable: {path}")
    return st


def validate_dest_root(raw_dest: Optional[str]) -> str:
    dest = (raw_dest if raw_dest is not None else os.environ.get("DEST_ROOT", "")).strip()
    if not dest:
        raise LaunchError("dest_root_missing", "DEST_ROOT or --dest-root is required", code=EXIT_USAGE)
    if not os.path.isabs(dest) or dest == "/":
        raise LaunchError("dest_root_invalid", f"DEST_ROOT must be an absolute non-root path: {dest}")
    if dest != os.path.realpath(dest):
        raise LaunchError("dest_root_invalid", f"DEST_ROOT must be a physical canonical path: {dest}")
    _require_private_dir(dest, "DEST_ROOT", "dest_root_invalid")
    return dest


def read_last_deployed(dest_root: str) -> str:
    state_dir = os.path.join(dest_root, "state")
    gate_dir = os.path.join(state_dir, "deploy-main")
    cursor = os.path.join(gate_dir, "last-deployed")

    for path, label in ((state_dir, "state"), (gate_dir, "state/deploy-main")):
        try:
            st = os.lstat(path)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise LaunchError("last_deployed_missing", f"missing {cursor}") from exc
            raise LaunchError("last_deployed_invalid", f"cannot stat {label}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise LaunchError("last_deployed_invalid", f"{label} must be a real directory: {path}")
        if st.st_uid != os.getuid() or (st.st_mode & 0o022):
            raise LaunchError("last_deployed_invalid", f"{label} owner or permissions invalid: {path}")

    fd = -1
    try:
        try:
            st = os.lstat(cursor)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise LaunchError("last_deployed_missing", f"last-deployed file missing: {cursor}") from exc
            raise LaunchError("last_deployed_invalid", f"cannot stat last-deployed: {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise LaunchError("last_deployed_invalid", f"last-deployed must be a regular file: {cursor}")
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise LaunchError("last_deployed_invalid", f"last-deployed must be owned by user with mode 0600: {cursor}")
        fd = os.open(cursor, os.O_RDONLY | O_NOFOLLOW)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or stat.S_IMODE(fst.st_mode) != 0o600:
            raise LaunchError("last_deployed_invalid", f"last-deployed metadata invalid after open: {cursor}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw = fh.read(257)
    except LaunchError:
        if fd >= 0:
            os.close(fd)
        raise
    except (OSError, UnicodeDecodeError) as exc:
        if fd >= 0:
            os.close(fd)
        raise LaunchError("last_deployed_invalid", f"failed reading last-deployed: {exc}") from exc

    if len(raw) > 256:
        raise LaunchError("last_deployed_invalid", f"last-deployed exceeds 256 bytes: {cursor}")
    sha = raw.strip()
    if not SHA_RE.fullmatch(sha):
        raise LaunchError("last_deployed_invalid", f"last-deployed is not a valid 40-hex commit SHA: {cursor}")
    return sha.lower()


def _ensure_engines_dir(dest_root: str) -> str:
    engines_dir = os.path.join(dest_root, "engines")
    try:
        os.lstat(engines_dir)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            raise LaunchError("engine_dir_invalid", f"cannot inspect engines dir: {exc}") from exc
        try:
            os.mkdir(engines_dir, 0o700)
        except FileExistsError:
            pass
        except OSError as mk_exc:
            raise LaunchError("engine_create_failed", f"cannot create engines dir ({engines_dir}): {mk_exc}") from mk_exc
    _require_private_dir(engines_dir, "engines directory", "engine_dir_invalid")
    return engines_dir


class DeployLock:
    """Exclusive mkdir lock matching scripts/deploy-main.sh (<dest_root>/.deploy-lock)."""

    def __init__(self, dest_root: str, timeout_s: float) -> None:
        self.lock_dir = os.path.join(dest_root, ".deploy-lock")
        self.timeout_s = timeout_s
        self._acquired = False
        self._prev_handlers: Dict[int, object] = {}

    def _handle_signal(self, signum: int, _frame: object) -> None:
        self.release()
        prev = self._prev_handlers.get(signum, signal.SIG_DFL)
        signal.signal(signum, signal.SIG_DFL if callable(prev) else prev)
        os.kill(os.getpid(), signum)

    def acquire(self) -> None:
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                os.mkdir(self.lock_dir, 0o700)
                self._acquired = True
                for sig in (signal.SIGINT, signal.SIGTERM):
                    try:
                        self._prev_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, self._handle_signal)
                    except (ValueError, OSError):
                        pass
                return
            except FileExistsError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LaunchError(
                        "deploy_lock_busy",
                        f"deploy lock held ({self.lock_dir}); timed out after {self.timeout_s:g}s",
                    )
                time.sleep(min(DEPLOY_LOCK_POLL_S, remaining))
            except OSError as exc:
                raise LaunchError("deploy_lock_failed", f"cannot acquire deploy lock ({self.lock_dir}): {exc}") from exc

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            os.rmdir(self.lock_dir)
        except OSError:
            pass
        for sig, prev in list(self._prev_handlers.items()):
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        self._prev_handlers.clear()

    def __enter__(self) -> "DeployLock":
        self.acquire()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.release()


def acquire_engine_lock(lock_path: str, *, exclusive: bool, nonblocking: bool) -> Optional[int]:
    """Acquire an fcntl.flock lock verified against unlink races via fstat == lstat.

    Returns the open file descriptor on success, or None when nonblocking=True
    and the lock is currently held by another process.
    """
    mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | (fcntl.LOCK_NB if nonblocking else 0)
    open_flags = os.O_RDWR | os.O_CREAT | O_NOFOLLOW
    for _ in range(32):
        fd = -1
        try:
            try:
                st_pre = os.lstat(lock_path)
            except FileNotFoundError:
                st_pre = None
            else:
                if stat.S_ISLNK(st_pre.st_mode) or not stat.S_ISREG(st_pre.st_mode):
                    raise LaunchError("lock_file_invalid", f"lock path is not a regular file: {lock_path}")
                if st_pre.st_uid != os.getuid():
                    raise LaunchError("lock_file_invalid", f"lock path owner mismatch: {lock_path}")

            fd = os.open(lock_path, open_flags, 0o600)
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid():
                raise LaunchError("lock_file_invalid", f"lock file invalid after open: {lock_path}")
            try:
                fcntl.flock(fd, mode)
            except OSError as exc:
                if nonblocking and exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    os.close(fd)
                    fd = -1
                    return None
                raise LaunchError("lock_failed", f"flock failed on {lock_path}: {exc}") from exc

            try:
                st_post = os.lstat(lock_path)
            except FileNotFoundError:
                os.close(fd)
                fd = -1
                if nonblocking:
                    continue
                continue
            if stat.S_ISLNK(st_post.st_mode) or not stat.S_ISREG(st_post.st_mode):
                raise LaunchError("lock_file_invalid", f"lock path replaced by non-regular file: {lock_path}")
            if fst.st_ino == st_post.st_ino and fst.st_dev == st_post.st_dev:
                return fd
            os.close(fd)
            fd = -1
        except LaunchError:
            if fd >= 0:
                os.close(fd)
            raise
        except OSError as exc:
            if fd >= 0:
                os.close(fd)
            raise LaunchError("lock_failed", f"cannot open or lock {lock_path}: {exc}") from exc
    raise LaunchError("lock_failed", f"lock file contention exceeded retries: {lock_path}")


def _verify_installed_drift_check(dest_root: str) -> str:
    scripts_dir = os.path.join(dest_root, "scripts")
    _require_private_dir(scripts_dir, "installed scripts dir", "installed_drift_check_invalid")
    checker = os.path.join(scripts_dir, "drift-check.sh")
    try:
        st = os.lstat(checker)
    except OSError as exc:
        raise LaunchError("installed_drift_check_invalid", f"installed drift-check.sh missing: {checker}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise LaunchError("installed_drift_check_invalid", f"installed drift-check.sh must be a regular file: {checker}")
    if st.st_uid != os.getuid() or (st.st_mode & 0o022) or not os.access(checker, os.R_OK):
        raise LaunchError("installed_drift_check_invalid", f"installed drift-check.sh permissions invalid: {checker}")
    return checker


def _check_clean_deploy_state(dest_root: str) -> str:
    try:
        names = os.listdir(dest_root)
    except OSError as exc:
        raise LaunchError("dest_root_invalid", f"cannot list DEST_ROOT ({dest_root}): {exc}") from exc
    stages = sorted(name for name in names if name.startswith(".stage."))
    if stages:
        raise LaunchError(
            "deploy_interrupted",
            f"leftover deploy stage directory found in DEST_ROOT: {', '.join(stages)}",
        )
    release_dir = os.path.join(dest_root, "release")
    try:
        st = os.lstat(release_dir)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise LaunchError("release_missing", f"release directory missing: {release_dir}") from exc
        raise LaunchError("release_invalid", f"cannot inspect release directory: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise LaunchError("release_invalid", f"release directory must be a user-owned real directory: {release_dir}")
    return release_dir


def _resolve_src_root(raw_src: Optional[str]) -> str:
    if raw_src is not None and raw_src.strip():
        candidate = raw_src.strip()
    else:
        candidate = os.environ.get("SRC_ROOT", "").strip() or os.environ.get("WORKRO_OPS_ENGINE", "").strip()
    if not candidate:
        raise LaunchError(
            "src_root_missing",
            "SRC_ROOT, --src-root, or WORKRO_OPS_ENGINE is required to verify release via installed drift-check.sh",
        )
    real = os.path.realpath(os.path.expanduser(candidate))
    if not os.path.isdir(real):
        raise LaunchError("src_root_invalid", f"source repository directory does not exist: {real}")
    return real


def _prepare_bare_commit_shim(src_root: str, commit: str, temp_dir: str) -> str:
    """Create a side-effect-free temporary bare git dir whose HEAD is <commit>."""
    common_cp = _run_git(src_root, "rev-parse", "--git-common-dir")
    if common_cp.returncode != 0 or not common_cp.stdout.strip():
        raise LaunchError("src_root_invalid", f"cannot resolve git common dir for {src_root}")
    common_raw = common_cp.stdout.strip()
    common_dir = common_raw if os.path.isabs(common_raw) else os.path.join(src_root, common_raw)
    objects_dir = os.path.realpath(os.path.join(common_dir, "objects"))
    if not os.path.isdir(objects_dir):
        raise LaunchError("src_root_invalid", f"git objects directory missing: {objects_dir}")

    bare_dir = os.path.join(temp_dir, "repo.git")
    init_cp = subprocess.run(
        ["git", "init", "--bare", "-q", bare_dir],
        env=_clean_git_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=GIT_TIMEOUT_S,
    )
    if init_cp.returncode != 0:
        raise LaunchError("git_failed", f"git init --bare failed: {init_cp.stderr.strip()}")

    alt_lines = [objects_dir]
    src_alt = os.path.join(objects_dir, "info", "alternates")
    if os.path.isfile(src_alt):
        with open(src_alt, "r", encoding="utf-8") as fh:
            for line in fh:
                entry = line.strip()
                if entry and not entry.startswith("#"):
                    resolved = entry if os.path.isabs(entry) else os.path.realpath(os.path.join(objects_dir, entry))
                    if resolved not in alt_lines:
                        alt_lines.append(resolved)

    alt_path = os.path.join(bare_dir, "objects", "info", "alternates")
    os.makedirs(os.path.dirname(alt_path), exist_ok=True)
    with open(alt_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(alt_lines) + "\n")
    with open(os.path.join(bare_dir, "HEAD"), "w", encoding="ascii") as fh:
        fh.write(commit + "\n")
    return bare_dir


def verify_release_matches_commit(dest_root: str, commit: str, raw_src: Optional[str]) -> str:
    """Verify DEST_ROOT/release matches <commit> using installed read-only drift-check.sh (T5)."""
    release_dir = _check_clean_deploy_state(dest_root)
    checker = _verify_installed_drift_check(dest_root)
    src_root = _resolve_src_root(raw_src)

    cp_commit = _run_git(src_root, "rev-parse", "--verify", "-q", f"{commit}^{{commit}}")
    if cp_commit.returncode != 0 or cp_commit.stdout.strip().lower() != commit:
        raise LaunchError(
            "src_commit_missing",
            f"last-deployed commit {commit} not found in source repository {src_root}",
        )

    cp_head = _run_git(src_root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    src_head = cp_head.stdout.strip().lower() if cp_head.returncode == 0 else ""

    temp_shim_root: Optional[str] = None
    try:
        if src_head == commit:
            check_src = src_root
        else:
            temp_shim_root = tempfile.mkdtemp(prefix="workro-drift-src-")
            check_src = _prepare_bare_commit_shim(src_root, commit, temp_shim_root)

        env = _clean_git_env(
            {
                "DEST_ROOT": dest_root,
                "SRC_ROOT": check_src,
                "WORKRO_DEPLOY_SHA": commit,
            }
        )
        try:
            cp = subprocess.run(
                ["bash", checker],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=DRIFT_CHECK_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise LaunchError("release_drift", f"installed drift-check.sh failed to execute: {exc}") from exc

        expected_line = f"drift=0 {commit}"
        out_lines = [ln.strip() for ln in cp.stdout.splitlines() if ln.strip()]
        if cp.returncode != 0 or expected_line not in out_lines:
            detail = " ".join((cp.stderr or cp.stdout or f"rc={cp.returncode}").split())[:240]
            raise LaunchError(
                "release_drift",
                f"release does not match last-deployed commit {commit} (rc={cp.returncode}): {detail}",
            )
    finally:
        if temp_shim_root is not None:
            shutil.rmtree(temp_shim_root, ignore_errors=True)
    return release_dir


def compute_tree_hash(root: str) -> str:
    """Compute a deterministic SHA-256 hash over relative paths, types, exec bits, sizes, and bytes."""
    root_path = os.path.abspath(root)
    try:
        st_root = os.lstat(root_path)
    except OSError as exc:
        raise LaunchError("engine_dir_invalid", f"cannot stat engine directory ({root_path}): {exc}") from exc
    if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode):
        raise LaunchError("engine_dir_invalid", f"engine path is not a real directory: {root_path}")

    hasher = hashlib.sha256()

    def walk_dir(abs_dir: str, rel_prefix: str) -> None:
        try:
            names = sorted(os.listdir(abs_dir))
        except OSError as exc:
            raise LaunchError("engine_dir_invalid", f"cannot list engine subdir ({abs_dir}): {exc}") from exc
        for name in names:
            full = os.path.join(abs_dir, name)
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            try:
                st = os.lstat(full)
            except OSError as exc:
                raise LaunchError("engine_dir_invalid", f"cannot stat engine entry ({rel}): {exc}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise LaunchError("engine_dir_invalid", f"symlink forbidden inside engine directory: {rel}")
            if stat.S_ISDIR(st.st_mode):
                hasher.update(b"D\0")
                hasher.update(rel.encode("utf-8", "surrogateescape"))
                hasher.update(b"\0\n")
                walk_dir(full, rel)
            elif stat.S_ISREG(st.st_mode):
                exec_flag = b"1" if (st.st_mode & 0o111) else b"0"
                file_hasher = hashlib.sha256()
                total = 0
                fd = -1
                try:
                    fd = os.open(full, os.O_RDONLY | O_NOFOLLOW)
                    fst = os.fstat(fd)
                    if not stat.S_ISREG(fst.st_mode):
                        raise LaunchError("engine_dir_invalid", f"non-regular file inside engine directory: {rel}")
                    with os.fdopen(fd, "rb") as fh:
                        fd = -1
                        while True:
                            chunk = fh.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            total += len(chunk)
                            file_hasher.update(chunk)
                except LaunchError:
                    if fd >= 0:
                        os.close(fd)
                    raise
                except OSError as exc:
                    if fd >= 0:
                        os.close(fd)
                    raise LaunchError("engine_dir_invalid", f"cannot read engine file ({rel}): {exc}") from exc
                hasher.update(b"F\0")
                hasher.update(rel.encode("utf-8", "surrogateescape"))
                hasher.update(b"\0")
                hasher.update(exec_flag)
                hasher.update(b"\0")
                hasher.update(str(total).encode("ascii"))
                hasher.update(b"\0")
                hasher.update(file_hasher.hexdigest().encode("ascii"))
                hasher.update(b"\n")
            else:
                raise LaunchError("engine_dir_invalid", f"unsupported file type inside engine directory: {rel}")

    walk_dir(root_path, "")
    return hasher.hexdigest()


def _atomic_write_file(target_path: str, data: bytes, mode: int, reason: str) -> None:
    parent = os.path.dirname(target_path)
    base = os.path.basename(target_path)
    try:
        st = os.lstat(target_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LaunchError(reason, f"cannot inspect {target_path}: {exc}") from exc
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise LaunchError(reason, f"target must be a regular file (not symlink/dir): {target_path}")
        if st.st_uid != os.getuid():
            raise LaunchError(reason, f"target owner mismatch: {target_path}")

    tmp_path = os.path.join(parent, f".{base}.{os.getpid()}.{secrets.token_hex(6)}")
    fd = -1
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600)
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, target_path)
    except OSError as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise LaunchError(reason, f"failed writing {target_path}: {exc}") from exc


def _fsync_dir(path: str) -> None:
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _rmtree_readonly_safe(root: str) -> None:
    """Remove a directory tree containing read-only dirs/files without following symlinks."""
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        os.unlink(root)
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(root)
        return

    def unlock_and_remove(abs_dir: str) -> None:
        os.chmod(abs_dir, 0o700)
        for name in os.listdir(abs_dir):
            full = os.path.join(abs_dir, name)
            entry_st = os.lstat(full)
            if stat.S_ISDIR(entry_st.st_mode) and not stat.S_ISLNK(entry_st.st_mode):
                unlock_and_remove(full)
            else:
                os.unlink(full)
        os.rmdir(abs_dir)

    unlock_and_remove(root)


def _copy_release_readonly(src_dir: str, dst_dir: str) -> None:
    """Copy src_dir into dst_dir rejecting non-regular/symlink entries and chmodding read-only."""
    dirs_to_freeze: List[str] = []

    def copy_walk(cur_src: str, cur_dst: str) -> None:
        dirs_to_freeze.append(cur_dst)
        for name in sorted(os.listdir(cur_src)):
            s_path = os.path.join(cur_src, name)
            d_path = os.path.join(cur_dst, name)
            st = os.lstat(s_path)
            if stat.S_ISLNK(st.st_mode):
                raise LaunchError("release_invalid", f"symlink forbidden in release tree: {s_path}")
            if stat.S_ISDIR(st.st_mode):
                os.mkdir(d_path, 0o700)
                copy_walk(s_path, d_path)
            elif stat.S_ISREG(st.st_mode):
                src_fd = -1
                dst_fd = -1
                try:
                    src_fd = os.open(s_path, os.O_RDONLY | O_NOFOLLOW)
                    fst = os.fstat(src_fd)
                    if not stat.S_ISREG(fst.st_mode):
                        raise LaunchError("release_invalid", f"non-regular file in release tree: {s_path}")
                    file_mode = 0o500 if (fst.st_mode & 0o111) else 0o400
                    dst_fd = os.open(d_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600)
                    with os.fdopen(src_fd, "rb") as s_fh:
                        src_fd = -1
                        with os.fdopen(dst_fd, "wb") as d_fh:
                            dst_fd = -1
                            shutil.copyfileobj(s_fh, d_fh, length=CHUNK_SIZE)
                            os.fchmod(d_fh.fileno(), file_mode)
                finally:
                    if src_fd >= 0:
                        os.close(src_fd)
                    if dst_fd >= 0:
                        os.close(dst_fd)
            else:
                raise LaunchError("release_invalid", f"unsupported entry in release tree: {s_path}")

    try:
        copy_walk(src_dir, dst_dir)
        # Freeze directories bottom-up so child permissions can be updated first.
        for path in reversed(dirs_to_freeze):
            os.chmod(path, 0o500)
    except LaunchError:
        raise
    except OSError as exc:
        raise LaunchError("engine_create_failed", f"failed copying release into engine directory: {exc}") from exc


def materialize_engine(dest_root: str, commit: str, raw_src: Optional[str]) -> str:
    """Create <dest_root>/engines/<commit> from verified release if it does not yet exist."""
    engines_dir = _ensure_engines_dir(dest_root)
    target_dir = engine_dir_path(dest_root, commit)
    hash_path = engine_hash_path(dest_root, commit)

    try:
        st = os.lstat(target_dir)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise LaunchError("engine_dir_invalid", f"cannot inspect engine directory ({target_dir}): {exc}") from exc

    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise LaunchError("engine_dir_invalid", f"engine path exists but is not a real directory: {target_dir}")
        if st.st_uid != os.getuid() or (st.st_mode & 0o022):
            raise LaunchError("engine_dir_invalid", f"engine directory owner or permissions invalid: {target_dir}")
        return target_dir

    # Directory does not exist yet: verify release matches last-deployed (T5) BEFORE copying.
    release_dir = verify_release_matches_commit(dest_root, commit, raw_src)

    tmp_dir: Optional[str] = None
    try:
        try:
            tmp_dir = tempfile.mkdtemp(prefix=f".tmp-{commit}-", dir=engines_dir)
            os.chmod(tmp_dir, 0o700)
        except OSError as exc:
            raise LaunchError("engine_create_failed", f"cannot create staging sibling in {engines_dir}: {exc}") from exc

        _copy_release_readonly(release_dir, tmp_dir)
        tree_hash = compute_tree_hash(tmp_dir)
        _atomic_write_file(hash_path, (tree_hash + "\n").encode("ascii"), 0o400, "engine_create_failed")
        try:
            try:
                os.rename(tmp_dir, target_dir)
            except PermissionError:
                # macOS/BSD requires write bit on the source directory itself to rename it.
                os.chmod(tmp_dir, 0o700)
                os.rename(tmp_dir, target_dir)
                os.chmod(target_dir, 0o500)
        except OSError as exc:
            try:
                os.unlink(hash_path)
            except OSError:
                pass
            raise LaunchError("engine_create_failed", f"cannot rename staged engine into place ({target_dir}): {exc}") from exc
        tmp_dir = None
        _fsync_dir(engines_dir)
        return target_dir
    finally:
        if tmp_dir is not None:
            try:
                _rmtree_readonly_safe(tmp_dir)
            except OSError:
                pass


def read_recorded_tree_hash(hash_path: str) -> str:
    fd = -1
    try:
        try:
            st = os.lstat(hash_path)
        except OSError as exc:
            raise LaunchError("tree_hash_record_invalid", f"missing or unreadable tree hash record ({hash_path}): {exc}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise LaunchError("tree_hash_record_invalid", f"tree hash record is not a regular file: {hash_path}")
        if st.st_uid != os.getuid() or (st.st_mode & 0o022):
            raise LaunchError("tree_hash_record_invalid", f"tree hash record owner or permissions invalid: {hash_path}")
        fd = os.open(hash_path, os.O_RDONLY | O_NOFOLLOW)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or (fst.st_mode & 0o022):
            raise LaunchError("tree_hash_record_invalid", f"tree hash record invalid after open: {hash_path}")
        with os.fdopen(fd, "r", encoding="ascii") as fh:
            fd = -1
            raw = fh.read(257)
    except LaunchError:
        if fd >= 0:
            os.close(fd)
        raise
    except (OSError, UnicodeDecodeError) as exc:
        if fd >= 0:
            os.close(fd)
        raise LaunchError("tree_hash_record_invalid", f"failed reading tree hash record ({hash_path}): {exc}") from exc

    digest = raw.strip()
    if not HASH64_RE.fullmatch(digest):
        raise LaunchError("tree_hash_record_invalid", f"tree hash record is not a valid 64-hex SHA-256: {hash_path}")
    return digest


def verify_engine_dir(dest_root: str, commit: str) -> Tuple[str, str, str]:
    engine_dir = engine_dir_path(dest_root, commit)
    hash_path = engine_hash_path(dest_root, commit)
    _require_private_dir(engine_dir, "engine directory", "engine_dir_invalid")
    recorded = read_recorded_tree_hash(hash_path)
    actual = compute_tree_hash(engine_dir)
    if actual != recorded:
        raise LaunchError(
            "tree_hash_mismatch",
            f"engine directory {engine_dir} tree hash {actual} differs from recorded {recorded}",
        )
    driver = os.path.join(engine_dir, "bin", "workro-run")
    try:
        st = os.lstat(driver)
    except OSError as exc:
        raise LaunchError("driver_missing", f"pinned driver missing ({driver}): {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or not os.access(driver, os.X_OK):
        raise LaunchError("driver_missing", f"pinned driver is not an executable regular file: {driver}")
    return engine_dir, actual, driver


def extract_run_dirs(driver_args: Sequence[str]) -> Tuple[Optional[str], Optional[str]]:
    """Inspect forwarded workro-run args for --state-dir and --config-dir without mutating them."""
    state_dir: Optional[str] = None
    config_dir: Optional[str] = None
    i = 0
    n = len(driver_args)
    while i < n:
        tok = driver_args[i]
        if tok == "--":
            break
        if tok == "--state-dir":
            if i + 1 >= n:
                raise LaunchError("invalid_args", "--state-dir requires a value", code=EXIT_USAGE)
            state_dir = driver_args[i + 1]
            i += 2
            continue
        if tok.startswith("--state-dir="):
            state_dir = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--config-dir":
            if i + 1 >= n:
                raise LaunchError("invalid_args", "--config-dir requires a value", code=EXIT_USAGE)
            config_dir = driver_args[i + 1]
            i += 2
            continue
        if tok.startswith("--config-dir="):
            config_dir = tok.split("=", 1)[1]
            i += 1
            continue
        i += 1
    return state_dir, config_dir


def resolve_run_state_dir(driver_args: Sequence[str]) -> str:
    explicit_sd, explicit_cfg = extract_run_dirs(driver_args)
    if isinstance(explicit_cfg, str) and explicit_cfg.strip():
        raw_cfg = explicit_cfg.strip()
    else:
        env_cfg = os.environ.get("WORKRO_CONFIG_DIR", "")
        raw_cfg = env_cfg.strip() if env_cfg.strip() else str(Path.home() / ".config" / "workro")
    cfg_dir = os.path.realpath(os.path.expanduser(raw_cfg))
    raw_sd = explicit_sd or os.environ.get("WORKRO_STATE_DIR") or os.path.join(cfg_dir, "state")
    state_dir = os.path.realpath(os.path.expanduser(raw_sd))
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise LaunchError("state_dir_invalid", f"cannot create run state dir ({state_dir}): {exc}") from exc
    try:
        st = os.lstat(state_dir)
    except OSError as exc:
        raise LaunchError("state_dir_invalid", f"cannot stat run state dir ({state_dir}): {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise LaunchError("state_dir_invalid", f"run state dir must be a user-owned real directory: {state_dir}")
    return state_dir


def write_engine_record(state_dir: str, commit: str, tree_hash: str, engine_dir: str) -> str:
    resolved_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = (
        json.dumps(
            {
                "commit": commit,
                "tree_hash": tree_hash,
                "directory": engine_dir,
                "resolved_at": resolved_at,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    record_path = os.path.join(state_dir, "engine.json")
    _atomic_write_file(record_path, payload, 0o600, "engine_record_invalid")
    return record_path


def _parse_timeout(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise LaunchError("invalid_args", f"invalid --deploy-lock-timeout: {raw!r}", code=EXIT_USAGE) from exc
    if not math.isfinite(val) or val < 0:
        raise LaunchError("invalid_args", f"--deploy-lock-timeout must be >= 0: {raw!r}", code=EXIT_USAGE)
    return val


def parse_launch_argv(argv: Sequence[str]) -> Tuple[Optional[str], Optional[str], float, List[str]]:
    dest_root: Optional[str] = None
    src_root: Optional[str] = None
    lock_timeout = DEFAULT_DEPLOY_LOCK_TIMEOUT_S

    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if tok == "--dest-root":
            if i + 1 >= n or not argv[i + 1]:
                raise LaunchError("invalid_args", "--dest-root requires a value", code=EXIT_USAGE)
            dest_root = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--dest-root="):
            val = tok.split("=", 1)[1]
            if not val:
                raise LaunchError("invalid_args", "--dest-root requires a value", code=EXIT_USAGE)
            dest_root = val
            i += 1
            continue
        if tok == "--src-root":
            if i + 1 >= n or not argv[i + 1]:
                raise LaunchError("invalid_args", "--src-root requires a value", code=EXIT_USAGE)
            src_root = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--src-root="):
            val = tok.split("=", 1)[1]
            if not val:
                raise LaunchError("invalid_args", "--src-root requires a value", code=EXIT_USAGE)
            src_root = val
            i += 1
            continue
        if tok == "--deploy-lock-timeout":
            if i + 1 >= n or not argv[i + 1]:
                raise LaunchError("invalid_args", "--deploy-lock-timeout requires a value", code=EXIT_USAGE)
            lock_timeout = _parse_timeout(argv[i + 1])
            i += 2
            continue
        if tok.startswith("--deploy-lock-timeout="):
            lock_timeout = _parse_timeout(tok.split("=", 1)[1])
            i += 1
            continue
        break
    return dest_root, src_root, lock_timeout, list(argv[i:])


def cmd_launch(argv: Sequence[str]) -> int:
    raw_dest, raw_src, lock_timeout, driver_args = parse_launch_argv(argv)
    dest_root = validate_dest_root(raw_dest)

    lock_fd = -1
    try:
        with DeployLock(dest_root, lock_timeout):
            commit = read_last_deployed(dest_root)
            _ensure_engines_dir(dest_root)
            lock_path = engine_lock_path(dest_root, commit)
            acquired = acquire_engine_lock(lock_path, exclusive=False, nonblocking=False)
            if acquired is None:
                raise LaunchError("lock_failed", f"could not acquire shared lock: {lock_path}")
            lock_fd = acquired
            materialize_engine(dest_root, commit, raw_src)

        # .deploy-lock is now released; we still hold LOCK_SH on <commit>.lock.
        engine_dir, tree_hash, driver_path = verify_engine_dir(dest_root, commit)
        state_dir = resolve_run_state_dir(driver_args)
        write_engine_record(state_dir, commit, tree_hash, engine_dir)

        os.set_inheritable(lock_fd, True)
        exec_env = dict(os.environ)
        exec_env["PYTHONDONTWRITEBYTECODE"] = "1"
        exec_env["WORKRO_ENGINE_LOCK_FD"] = str(lock_fd)
        try:
            os.execve(driver_path, [driver_path, *driver_args], exec_env)
        except OSError as exc:
            raise LaunchError("exec_failed", f"failed to exec {driver_path}: {exc}") from exc
    except Exception:
        if lock_fd >= 0:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        raise
    return 0


def cmd_cleanup(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="workro-launch.sh cleanup",
        allow_abbrev=False,
        description="Remove unused pinned engine directories that are not last-deployed.",
    )
    parser.add_argument("--dest-root", default=None, help="Deployment root (defaults to DEST_ROOT).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary.")
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_USAGE

    dest_root = validate_dest_root(args.dest_root)
    last_deployed = read_last_deployed(dest_root)

    engines_dir = os.path.join(dest_root, "engines")
    try:
        os.lstat(engines_dir)
    except FileNotFoundError:
        summary = {"last_deployed": last_deployed, "removed": [], "kept": {}}
        if args.as_json:
            print(json.dumps(summary, sort_keys=True))
        else:
            print("cleanup: removed=0 kept=0")
        return 0
    _require_private_dir(engines_dir, "engines directory", "engine_dir_invalid")

    removed: List[str] = []
    kept: Dict[str, str] = {}

    for entry in sorted(os.listdir(engines_dir)):
        if not SHA_LOWER_RE.fullmatch(entry):
            continue
        full = os.path.join(engines_dir, entry)
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            continue
        except OSError:
            kept[entry] = "uninspectable"
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            kept[entry] = "not_a_real_dir"
            continue
        if entry == last_deployed:
            kept[entry] = "last_deployed"
            continue

        lock_path = engine_lock_path(dest_root, entry)
        try:
            lock_fd = acquire_engine_lock(lock_path, exclusive=True, nonblocking=True)
        except LaunchError:
            kept[entry] = "lock_error"
            continue
        if lock_fd is None:
            kept[entry] = "in_use"
            continue

        try:
            # Re-check last-deployed while holding LOCK_EX; never remove while unsure.
            try:
                current_last = read_last_deployed(dest_root)
            except LaunchError:
                kept[entry] = "last_deployed_uncertain"
                continue
            if current_last == entry:
                kept[entry] = "last_deployed"
                continue

            if not os.path.isdir(full) or os.path.islink(full):
                continue

            removing = os.path.join(engines_dir, f".removing-{entry}-{os.getpid()}-{secrets.token_hex(6)}")
            try:
                os.rename(full, removing)
            except PermissionError:
                # macOS/BSD requires write bit on the source directory itself to rename it.
                os.chmod(full, 0o700)
                try:
                    os.rename(full, removing)
                except OSError:
                    try:
                        os.chmod(full, 0o500)
                    except OSError:
                        pass
                    raise
            _rmtree_readonly_safe(removing)

            hash_path = engine_hash_path(dest_root, entry)
            try:
                hst = os.lstat(hash_path)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISREG(hst.st_mode) and not stat.S_ISLNK(hst.st_mode):
                    os.unlink(hash_path)

            try:
                os.unlink(lock_path)
            except FileNotFoundError:
                pass
            removed.append(entry)
        finally:
            try:
                os.close(lock_fd)
            except OSError:
                pass

    summary = {"last_deployed": last_deployed, "removed": removed, "kept": kept}
    if args.as_json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(f"cleanup: removed={len(removed)} kept={len(kept)}")
    return 0


def _print_usage() -> None:
    print(
        "usage:\n"
        "  DEST_ROOT=/abs/deploy [SRC_ROOT=/abs/repo] workro-launch.sh [launch] "
        "[--dest-root PATH] [--src-root PATH] [--deploy-lock-timeout SEC] [--] <workro-run args...>\n"
        "  DEST_ROOT=/abs/deploy workro-launch.sh cleanup [--dest-root PATH] [--json]"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args or args[0] in ("-h", "--help"):
            _print_usage()
            return 0
        if args[0] == "cleanup":
            return cmd_cleanup(args[1:])
        if args[0] == "launch":
            if len(args) == 1 or args[1] in ("-h", "--help"):
                _print_usage()
                return 0
            return cmd_launch(args[1:])
        return cmd_launch(args)
    except LaunchError as exc:
        sys.stderr.write(f"workro-launch: refused ({exc.reason}): {exc.detail}\n")
        return exc.code


if __name__ == "__main__":
    sys.exit(main())
