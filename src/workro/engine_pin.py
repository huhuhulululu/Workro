"""Driver start check: bind a run to the engine commit it runs from.

bin/workro-run calls :func:`check_start` once per run, before any dispatch.
It refuses, each with its own named reason, to start from:

* ``run_busy`` an existing run held by another driver;
* ``run_lock_unavailable`` a run whose lock file cannot be opened or locked;
* ``engine_deploy_root_unavailable`` a configured deploy root that cannot be read or traversed;
* ``engine_deploy_root_unset`` a deployment marker that cannot identify a deployed root;
* ``engine_release_directory``  the deploy release directory (mutable; a later deploy swaps it mid-run);
* ``engine_not_git_checkout``   a tree that is not the top of a git checkout;
* ``engine_checkout_dirty``     a checkout with modified or untracked files;
* ``engine_pointer_missing``    no readable last-deployed pointer and no explicit pin;
* ``engine_commit_not_deployed`` a commit other than the last-deployed pointer without an explicit pin;
* ``engine_pin_mismatch``       an explicit pin naming a commit other than the tree's;
* ``engine_pin_invalid``        an explicit pin that is not a full commit sha.

On the first start it writes ``engine.json`` (``commit``, ``root``, ``recorded_at``, ``source``) in the run's
state directory; on resume it refuses with ``engine_resume_commit_changed`` when the tree's commit
differs from the recorded one.

The deploy root comes from ``WORKRO_DEPLOY_ROOT``, the ``deploy_root`` key of
``$WORKRO_CONFIG_DIR/deploy.json`` or, for unpinned starts, the last deployment's marker at
``$HOME/.local/state/workro/deploy-root``.
Development and test copies without a root or pin record ``source=unenforced`` (commit ``null`` outside a
checkout). Release directory detection and resume commit comparisons always apply.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

RECORD_NAME = "engine.json"
POINTER_PARTS = ("state", "deploy-main", "last-deployed")
DEPLOY_ROOT_ENV = "WORKRO_DEPLOY_ROOT"
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES", "GIT_COMMON_DIR",
                 "GIT_NAMESPACE", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
_MAX_SMALL = 65536
_RUN_LOCKS: dict[tuple[int, int], int] = {}
_RUN_LOCK_GUARD = Lock()


class EngineStartRefused(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail
        self.source: str | None = None


def _refuse(reason: str, detail: str):
    raise EngineStartRefused(reason, detail)


def _drop_inherited_locks() -> None:
    # LOCK_UN would also release the parent's lock on the shared open file description.
    for fd in _RUN_LOCKS.values():
        os.close(fd)
    _RUN_LOCKS.clear()
    _RUN_LOCK_GUARD.release()


# Serialize fork with acquisition so even a descriptor being opened by another batch thread
# is accounted for in the child. Python's os.open already closes descriptors on exec.
os.register_at_fork(before=_RUN_LOCK_GUARD.acquire, after_in_parent=_RUN_LOCK_GUARD.release,
                    after_in_child=_drop_inherited_locks)


def hold_run_lock(run_dir: str | os.PathLike) -> None:
    """Keep one exclusive flock per run until the driver exits, including across batch tasks."""
    run_dir = Path(run_dir)
    with _RUN_LOCK_GUARD:
        fd = None
        try:
            run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(run_dir / "run.lock", flags, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                _refuse("run_lock_unavailable", "run.lock is not a regular file")
            key = (info.st_dev, info.st_ino)
            if key in _RUN_LOCKS:
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _refuse("run_busy", "another driver holds run.lock")
            _RUN_LOCKS[key] = fd
            fd = None  # Ownership passed to the process-wide registry.
        except OSError as exc:
            _refuse("run_lock_unavailable", f"cannot lock run.lock ({exc.strerror})")
        finally:
            if fd is not None:
                os.close(fd)


def _read_regular(path: Path, label: str, reason: str, max_bytes: int = _MAX_SMALL) -> str | None:
    """Read a small regular file without following a final symlink. Missing returns None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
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
        _refuse(reason, f"{label} is not UTF-8")


def _validated_root(value, *, strip=True) -> Path:
    if not isinstance(value, str):
        _refuse("engine_deploy_config_invalid", "deploy_root must be a string")
    raw = value.strip() if strip else value
    if not os.path.isabs(raw) or "\0" in raw:
        _refuse("engine_deploy_config_invalid", "deploy root must be an absolute path")
    try:
        mode = os.stat(raw).st_mode
    except OSError as exc:
        _refuse("engine_deploy_root_unavailable", f"部署根目录无法访问（{exc.strerror}）")
    if (not stat.S_ISDIR(mode) or not mode & 0o444 or not mode & 0o111
            or not os.access(raw, os.R_OK | os.X_OK)):
        _refuse("engine_deploy_root_unavailable", "部署根目录必须是可读取、可进入的目录")
    return Path(os.path.realpath(raw))


def _marker_root(home: str) -> Path | None:
    marker = Path(home, ".local/state/workro/deploy-root")
    reason = "engine_deploy_root_unset"
    detail = "部署标记无效或缺少 last-deployed，请设置 WORKRO_DEPLOY_ROOT 或 deploy.json 中的 deploy_root"
    try:
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError:
        _refuse(reason, detail)
    # Reject FIFOs before opening them, and unreadable files even when running as root.
    if not stat.S_ISREG(mode) or not mode & 0o444:
        _refuse(reason, detail)
    try:
        text = _read_regular(marker, "deploy-root", reason)
        raw = (text or "").removesuffix("\n")
        if not os.path.isabs(raw) or any(c in raw for c in "\0\n\r"):
            _refuse(reason, detail)
        pointer = Path(raw).joinpath(*POINTER_PARTS)
        mode = pointer.lstat().st_mode
        if not stat.S_ISREG(mode) or not mode & 0o444:
            _refuse(reason, detail)
        # An execute-only root can still hold a readable pointer.
        fd = os.open(pointer, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.read(fd, 1)
        finally:
            os.close(fd)
    except (EngineStartRefused, OSError, ValueError):
        _refuse(reason, detail)
    return _validated_root(raw, strip=False)


def resolve_deploy_root(config_dir, environ, *, use_marker=True) -> tuple[Path | None, str]:
    """Identify the effective root and its source for the driver and doctor."""
    if DEPLOY_ROOT_ENV in environ:
        return _validated_root(environ[DEPLOY_ROOT_ENV]), "env"
    if config_dir is not None:
        text = _read_regular(Path(config_dir, "deploy.json"), "deploy.json", "engine_deploy_config_invalid")
        if text is not None:
            try:
                doc = json.loads(text)
            except ValueError:
                _refuse("engine_deploy_config_invalid", "deploy.json is not valid JSON")
            if not isinstance(doc, dict):
                _refuse("engine_deploy_config_invalid", "deploy.json is not a JSON object")
            if "deploy_root" in doc:
                return _validated_root(doc["deploy_root"]), "deploy.json"
    home = environ.get("HOME")
    if use_marker and home and os.path.isabs(home):
        try:
            root = _marker_root(home)
        except EngineStartRefused as exc:
            exc.source = "marker"
            raise
        if root is not None:
            return root, "marker"
    return None, "unset"


def deploy_root(config_dir: str | os.PathLike | None, environ, *, use_marker=True) -> Path | None:
    return resolve_deploy_root(config_dir, environ, use_marker=use_marker)[0]


def _within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def is_release_tree(root: Path, droot: Path | None) -> bool:
    if droot is not None and _within(root, droot / "release"):
        return True
    # A release directory names itself: <deploy root>/release beside <deploy root>/state/deploy-main.
    return any(p.name == "release" and (p.parent / "state" / "deploy-main").is_dir() for p in (root, *root.parents))


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(["git", "-C", str(root), *args], env=env, text=True,
                          capture_output=True, check=False, timeout=60)


def tree_commit(root: Path) -> str | None:
    """Commit of the checkout whose top level is exactly root, else None."""
    try:
        top = _git(root, "rev-parse", "--show-toplevel")
        if top.returncode or Path(os.path.realpath(top.stdout.strip())) != root:
            return None
        head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    except (OSError, subprocess.SubprocessError):
        return None
    sha = head.stdout.strip().lower()
    return sha if head.returncode == 0 and _SHA_RE.fullmatch(sha) else None


def tree_dirty(root: Path) -> str | None:
    try:
        st = _git(root, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git status failed ({type(exc).__name__})"
    if st.returncode:
        return "git status failed"
    lines = [line for line in st.stdout.splitlines() if line.strip()]
    return f"{len(lines)} changed or untracked path(s)" if lines else None


def read_pointer(droot: Path | None) -> str | None:
    if droot is None:
        return None
    path = droot.joinpath(*POINTER_PARTS)
    for parent in (droot / "state", droot / "state" / "deploy-main"):
        if os.path.islink(parent):
            _refuse("engine_pointer_invalid", "last-deployed pointer directory is a symlink")
    text = _read_regular(path, "last-deployed pointer", "engine_pointer_invalid", max_bytes=256)
    if text is None:
        return None
    sha = text.strip().lower()
    if not _SHA_RE.fullmatch(sha):
        _refuse("engine_pointer_invalid", "last-deployed pointer is not a full commit sha")
    return sha


def read_record(run_dir: Path) -> dict | None:
    text = _read_regular(run_dir / RECORD_NAME, RECORD_NAME, "engine_record_invalid")
    if text is None:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        _refuse("engine_record_invalid", f"{RECORD_NAME} is not valid JSON")
    commit = doc.get("commit") if isinstance(doc, dict) else 0
    if not isinstance(doc, dict) or not (commit is None or (isinstance(commit, str) and _SHA_RE.fullmatch(commit))):
        _refuse("engine_record_invalid", f"{RECORD_NAME} has no valid commit field")
    return doc


def _write_record(run_dir: Path, doc: dict) -> bool:
    """Create engine.json once; False when another start created it first."""
    payload = (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8")
    fd, temp = tempfile.mkstemp(prefix=".engine-", dir=run_dir)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temp, 0o400)
        try:
            os.link(temp, run_dir / RECORD_NAME)
        except FileExistsError:
            return False
    finally:
        os.unlink(temp)
    return True


def _check_commit(record: dict | None, commit: str | None, pin: str | None) -> None:
    if record is not None and record.get("commit") != commit:
        _refuse("engine_resume_commit_changed",
                f"run started from engine commit {record.get('commit')}, current tree is {commit}")
    if pin is not None and pin != commit:
        _refuse("engine_pin_mismatch", f"--engine-pin {pin} does not name the tree's commit {commit}")


def check_start(root, run_dir, config_dir=None, pin: str | None = None, environ=None, fail=None, *, now=None) -> dict:
    """Run the start check and return the engine record; refusals go to fail(message) when given."""
    try:
        return _check_start(Path(os.path.realpath(root)), Path(run_dir), config_dir, pin,
                            os.environ if environ is None else environ, now)
    except EngineStartRefused as exc:
        if fail is None:
            raise
        fail(f"engine start check refused: {exc.reason}: {exc.detail}")
        raise


def _check_start(root: Path, run_dir: Path, config_dir, pin, environ, now) -> dict:
    if pin is not None:
        pin = pin.strip().lower()
        if not _SHA_RE.fullmatch(pin):
            _refuse("engine_pin_invalid", "--engine-pin must name a full commit sha")
    droot = deploy_root(config_dir, environ, use_marker=pin is None)
    if is_release_tree(root, droot):
        _refuse("engine_release_directory", "refusing to run from the deploy release directory; "
                "start from a detached git checkout of the last-deployed commit")
    enforced = droot is not None or pin is not None
    # A plain copy cannot be the checkout root. Linked worktrees have a .git file.
    commit = tree_commit(root) if enforced or os.path.lexists(root / ".git") else None
    if enforced and commit is None:
        _refuse("engine_not_git_checkout", "engine tree is not the top of a git checkout")
    if enforced and (dirty := tree_dirty(root)):
        _refuse("engine_checkout_dirty", f"engine checkout is dirty: {dirty}")
    existing = run_dir.exists()
    if existing:
        hold_run_lock(run_dir)
    record = read_record(run_dir) if existing else None
    _check_commit(record, commit, pin)
    if record is not None:
        # The recorded commit binds a resumed run; a later deploy may have moved the pointer.
        return record
    source = "unenforced"
    if enforced:
        pointer = read_pointer(droot)
        if pointer is None and pin is None:
            _refuse("engine_pointer_missing", "no last-deployed pointer; pass --engine-pin <full sha> to start anyway")
        if pointer != commit and pin is None:
            _refuse("engine_commit_not_deployed",
                    f"tree commit {commit} differs from last-deployed {pointer}; pass --engine-pin {commit} to pin it")
        source = "last_deployed" if pointer == commit else "explicit_pin"
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = {"commit": commit, "root": str(root), "recorded_at": stamp, "source": source}
    if not existing:
        hold_run_lock(run_dir)
    if not _write_record(run_dir, doc):
        doc = read_record(run_dir) or {}
        _check_commit(doc, commit, pin)
    return doc
