"""Driver start check: bind a run to the engine commit it runs from.

bin/workro-run calls :func:`check_start` once per run, before any dispatch.
It refuses, each with its own named reason, to start from:

* ``engine_release_directory``  the deploy release directory (mutable; a later deploy swaps it mid-run);
* ``engine_not_git_checkout``   a tree that is not the top of a git checkout;
* ``engine_checkout_dirty``     a checkout with modified or untracked files;
* ``engine_pointer_missing``    no readable last-deployed pointer and no explicit pin;
* ``engine_commit_not_deployed`` a commit other than the last-deployed pointer without an explicit pin;
* ``engine_pin_mismatch``       an explicit pin naming a commit other than the tree's;
* ``engine_pin_invalid``        an explicit pin that is not a full commit sha.

On the first start it writes ``engine.json`` (``commit``, ``root``, ``recorded_at``) in the run's
state directory; on resume it refuses with ``engine_resume_commit_changed`` when the tree's commit
differs from the recorded one.

The deploy root comes from ``WORKRO_DEPLOY_ROOT`` or the ``deploy_root`` key of
``$WORKRO_CONFIG_DIR/deploy.json``. The checks are enforced when a deploy root is configured, when an
explicit pin is given, or when the tree itself is shaped like a release directory. A tree with none of
these (a development or test copy) still gets ``engine.json`` (commit ``null`` when not a checkout) and
the resume comparison, but no start refusal.
"""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

RECORD_NAME = "engine.json"
POINTER_PARTS = ("state", "deploy-main", "last-deployed")
DEPLOY_ROOT_ENV = "WORKRO_DEPLOY_ROOT"
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES", "GIT_COMMON_DIR",
                 "GIT_NAMESPACE", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
_MAX_SMALL = 65536


class EngineStartRefused(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail = reason, detail


def _refuse(reason: str, detail: str):
    raise EngineStartRefused(reason, detail)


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


def deploy_root(config_dir: str | os.PathLike | None, environ) -> Path | None:
    raw = (environ.get(DEPLOY_ROOT_ENV) or "").strip()
    if not raw and config_dir is not None:
        text = _read_regular(Path(config_dir, "deploy.json"), "deploy.json", "engine_deploy_config_invalid")
        if text is not None:
            try:
                doc = json.loads(text)
            except ValueError:
                _refuse("engine_deploy_config_invalid", "deploy.json is not valid JSON")
            if not isinstance(doc, dict):
                _refuse("engine_deploy_config_invalid", "deploy.json is not a JSON object")
            value = doc.get("deploy_root")
            if value is not None and not isinstance(value, str):
                _refuse("engine_deploy_config_invalid", "deploy.json deploy_root must be a string")
            raw = (value or "").strip()
    if not raw:
        return None
    if not os.path.isabs(raw):
        _refuse("engine_deploy_config_invalid", "deploy root must be an absolute path")
    return Path(os.path.realpath(raw))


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
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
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


def _check_resume(record: dict, commit: str | None) -> dict:
    if record.get("commit") != commit:
        _refuse("engine_resume_commit_changed",
                f"run started from engine commit {record.get('commit')}, current tree is {commit}")
    return record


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
    droot = deploy_root(config_dir, environ)
    if is_release_tree(root, droot):
        _refuse("engine_release_directory", "refusing to run from the deploy release directory; "
                "start from a detached git checkout of the last-deployed commit")
    enforced = droot is not None or pin is not None
    commit = tree_commit(root)
    if enforced and commit is None:
        _refuse("engine_not_git_checkout", "engine tree is not the top of a git checkout")
    if enforced and (dirty := tree_dirty(root)):
        _refuse("engine_checkout_dirty", f"engine checkout is dirty: {dirty}")
    if (record := read_record(run_dir)) is not None:
        # The recorded commit binds a resumed run; a later deploy may have moved the pointer.
        return _check_resume(record, commit)
    if pin is not None and pin != commit:
        _refuse("engine_pin_mismatch", f"--engine-pin {pin} does not name the tree's commit {commit}")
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
    if not _write_record(run_dir, doc):
        return _check_resume(read_record(run_dir) or {}, commit)
    return doc
