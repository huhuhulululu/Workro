#!/bin/sh
# This file is installed independently of the release. Keep it self-contained.
LC_ALL=C
export LC_ALL
invalid_request() {
    printf '%s\n' '{"ok":false,"reason":"invalid_request","commit":null,"pointer":null,"drift":true,"start_check_enforced":false,"release_sha256":null}'
    exit 1
}
case $# in
    0) case ${SSH_ORIGINAL_COMMAND-} in
           'deploy '*) commit=${SSH_ORIGINAL_COMMAND#deploy } ;;
           *) invalid_request ;;
       esac ;;
    2) [ "$1" = deploy ] || invalid_request; commit=$2 ;;
    *) invalid_request ;;
esac
case $commit in *[!0-9a-f]*) invalid_request ;; esac
[ "${#commit}" = 40 ] || invalid_request

unset WORKRO_DEPLOY_ROOT SRC_ROOT WORKRO_DEPLOY_SHA CDPATH
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
export GIT_NO_REPLACE_OBJECTS=1
umask 077
exec python3 -I -B - "$0" "$commit" <<'PY'
import fcntl
import hashlib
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
import time

script, commit = sys.argv[1:]
files = ("deploy-main.sh", "lib/deploy-gate.sh", "lib/deploy_gate.py", "drift-check.sh", "deploy-host.sh")
EMPTY_LOCK_STALE_SECONDS = 60.0
report = dict(ok=False, reason="host_error", commit=commit, pointer=None, drift=True,
              start_check_enforced=False, release_sha256=None)


def retry_delays(env_name, default):
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    parsed = []
    for tok in raw.replace(",", " ").split():
        try:
            val = float(tok)
        except ValueError:
            return default
        if not (0.0 <= val <= 10.0) or len(parsed) >= 4:
            return default
        parsed.append(val)
    return tuple(parsed) if parsed else default


def deploy_lock_is_active(root):
    lock_dir = root / ".deploy-lock"
    if not os.path.lexists(lock_dir):
        return False
    # If another deploy currently holds the exclusive flock on root, do not proceed.
    try:
        root_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return True
    try:
        try:
            fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            lst = os.lstat(lock_dir)
            if not stat.S_ISDIR(lst.st_mode) or lst.st_uid != os.getuid():
                return True
            for entry in os.listdir(root):
                if entry.startswith(".stage.") and os.path.lexists(root / entry / "previous"):
                    return True
            entries = os.listdir(lock_dir)
            now = time.time()
            if entries == []:
                return (now - lst.st_mtime) < EMPTY_LOCK_STALE_SECONDS
            if entries != ["pid"]:
                return True
            pid_path = lock_dir / "pid"
            pst = os.lstat(pid_path)
            if not stat.S_ISREG(pst.st_mode) or pst.st_uid != os.getuid():
                return True
            fd = os.open(pid_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                raw = os.read(fd, 32).decode("ascii", errors="strict").strip()
            finally:
                os.close(fd)
            if raw == "":
                return (now - pst.st_mtime) < EMPTY_LOCK_STALE_SECONDS
            if not re.fullmatch(r"[1-9][0-9]*", raw):
                return True
            pid = int(raw)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except OSError:
                return True
            try:
                cp = run(["ps", "-o", "stat=", "-p", str(pid)], capture=True)
            except OSError as exc:
                print(
                    f"deploy-host: ps check failed for live lock pid={pid}: {exc}; refusing to treat lock as stale",
                    file=sys.stderr,
                )
                return True
            status = (cp.stdout or b"").decode("ascii", errors="replace").strip()
            if cp.returncode != 0 or not re.fullmatch(r"[A-Za-z][A-Za-z+<>=-]*", status):
                print(
                    f"deploy-host: ps check failed for live lock pid={pid} rc={cp.returncode}; refusing to treat lock as stale",
                    file=sys.stderr,
                )
                return True
            return not status.startswith("Z")
        except (OSError, UnicodeDecodeError):
            return True
    finally:
        os.close(root_fd)


def run(args, capture=False, check=False, **kwargs):
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, start_new_session=True,
                          stdout=subprocess.PIPE if capture else sys.stderr, **kwargs) as child:
        try:
            output, _ = child.communicate()
        except KeyboardInterrupt:
            # Let the installed script run its EXIT trap and release its lock.
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            child.communicate()
            raise
        result = subprocess.CompletedProcess(args, child.returncode, output)
        if check:
            result.check_returncode()
        return result


def pointer(root):
    try:
        value = (root / "state/deploy-main/last-deployed").read_bytes()
    except FileNotFoundError:
        return None
    return value[:40].decode("ascii") if re.fullmatch(b"[0-9a-f]{40}\n?", value) else None


def release_hash(root):
    def failed(error):
        raise error

    paths = []
    for base, dirs, names in os.walk(os.fsencode(root), onerror=failed):
        for name in names:
            paths.append(os.path.relpath(os.path.join(base, name), os.fsencode(root)))
    digest = hashlib.sha256()
    for path in sorted(paths):
        with open(os.path.join(os.fsencode(root), path), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError
            digest.update(path + b"\0" + bytes([bool(info.st_mode & 0o111)]))
            digest.update(info.st_size.to_bytes(8, "big"))
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
    return digest.hexdigest()


def start_check(root):
    src = root / "release/src"
    # The release is stdlib-only. Import from its src directory even on a host
    # with another workro installed or an inherited PYTHONPATH.
    python = [sys.executable, "-E", "-S", "-B"]
    result = run([*python, "-m", "workro", "doctor", "--start-check"], capture=True, cwd=src)
    if result.returncode:
        return False
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or data.get("enforced") is not True or "reason" in data:
        return False
    check = ("import os, sys; from workro.engine_pin import deploy_root; "
             "from workro.policy import resolve_config_dir; "
             "sys.exit(str(deploy_root(resolve_config_dir(), os.environ)) != sys.argv[1])")
    return run([*python, "-c", check, root], cwd=src).returncode == 0


def verify(root, source):
    before = pointer(root)
    report["pointer"] = before
    checker = root / "scripts/drift-check.sh"
    drift = run(["bash", checker], env=dict(os.environ, SRC_ROOT=str(source), WORKRO_DEPLOY_SHA=commit))
    report["drift"] = drift.returncode != 0
    try:
        report["start_check_enforced"] = start_check(root)
    except (OSError, ValueError):
        pass
    try:
        report["release_sha256"] = release_hash(root / "release")
    except (OSError, ValueError):
        pass
    report["pointer"] = pointer(root)
    if os.path.lexists(root / ".deploy-lock"):
        return "host_busy"
    if before != commit or report["pointer"] != commit:
        return "pointer_changed"
    if report["drift"]:
        return "drift"
    if not report["start_check_enforced"]:
        return "start_check_failed"
    return "ok" if report["release_sha256"] else "host_error"


def deploy():
    home = os.environ.get("HOME", "")
    if not os.path.isabs(home):
        return "invalid_environment"
    config = os.environ.get("WORKRO_CONFIG_DIR", "").strip() or Path(home, ".config/workro")
    os.environ["WORKRO_CONFIG_DIR"] = str(Path(config).expanduser().absolute())
    scripts = Path(script).absolute().parent.resolve()
    root = scripts.parent
    os.environ["DEST_ROOT"] = str(root)
    if deploy_lock_is_active(root):
        return "host_busy"
    repo = (scripts / "repository").read_bytes().removesuffix(b"\n").decode("ascii")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_][a-z0-9._-]{0,99}", repo) or ".." in repo:
        return "host_error"
    with tempfile.TemporaryDirectory() as private:
        source = Path(private).resolve() / "source"
        url = f"https://github.com/{repo}.git"
        clone_delays = retry_delays("WORKRO_DEPLOY_CLONE_DELAYS", (1, 2))
        clone = None
        for attempt in range(len(clone_delays) + 1):
            if source.exists():
                shutil.rmtree(source, ignore_errors=True)
            clone = run(["git", "clone", "--single-branch", "--branch", "main", "--no-tags", "--", url, source])
            if clone.returncode == 2 and not source.exists():
                clone = run(["git", "clone", "--branch", "main", "--", url, source])
            if clone.returncode == 0:
                break
            if clone.returncode == 128 and attempt < len(clone_delays):
                delay = clone_delays[attempt]
                print(
                    f"deploy-host: retry {attempt + 1}/{len(clone_delays)} clone origin main failed rc={clone.returncode}; retrying in {delay}s",
                    file=sys.stderr,
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            break
        clone.check_returncode()
        git = ["git", "-C", source]
        expected = commit.encode()
        head = run([*git, "rev-parse", "--verify", "HEAD^{commit}"], capture=True, check=True)
        head_sha = head.stdout.rstrip(b"\n")
        if head_sha != expected:
            anc = run([*git, "merge-base", "--is-ancestor", commit, "HEAD"])
            if anc.returncode == 0:
                actual = head_sha.decode("ascii", errors="replace")
                print(
                    f"deploy-host: main_moved expected={commit} actual={actual} (expected already ancestor of HEAD)",
                    file=sys.stderr,
                )
                return "main_moved"
            fetch_delays = retry_delays("WORKRO_DEPLOY_FETCH_DELAYS", (1, 2, 3))
            short_circuited = False
            for attempt, delay in enumerate(fetch_delays, 1):
                if delay > 0:
                    time.sleep(delay)
                fetched = run([*git, "fetch", "--no-tags", "origin", "main"])
                if fetched.returncode != 0:
                    print(
                        f"deploy-host: retry {attempt}/{len(fetch_delays)} fetch origin main failed rc={fetched.returncode}",
                        file=sys.stderr,
                    )
                    continue
                fetched_head = run([*git, "rev-parse", "--verify", "FETCH_HEAD^{commit}"], capture=True)
                if fetched_head.returncode == 0:
                    fetched_sha = fetched_head.stdout.rstrip(b"\n")
                    if fetched_sha == expected:
                        cur = run([*git, "rev-parse", "--verify", "HEAD^{commit}"], capture=True)
                        if cur.returncode == 0 and cur.stdout.rstrip(b"\n") == expected:
                            head_sha = expected
                            break
                        reset = run([*git, "reset", "--hard", "FETCH_HEAD"])
                        if reset.returncode == 0:
                            cur = run([*git, "rev-parse", "--verify", "HEAD^{commit}"], capture=True, check=True)
                            head_sha = cur.stdout.rstrip(b"\n")
                            if head_sha == expected:
                                break
                    else:
                        head_sha = fetched_sha
                        anc = run([*git, "merge-base", "--is-ancestor", commit, "FETCH_HEAD"])
                        if anc.returncode == 0:
                            short_circuited = True
                            break
            if head_sha != expected:
                actual = head_sha.decode("ascii", errors="replace")
                suffix = " (expected already ancestor of FETCH_HEAD)" if short_circuited else f" after {len(fetch_delays)} fetch retries"
                print(
                    f"deploy-host: main_moved expected={commit} actual={actual}{suffix}",
                    file=sys.stderr,
                )
                return "main_moved"
        different = []
        for name in files:
            blob = run([*git, "show", f"{commit}:scripts/{name}"], capture=True)
            try:
                if blob.returncode == 0 and (scripts / name).read_bytes() == blob.stdout:
                    continue
            except OSError:
                pass
            different.append(name)
        if different:
            print("gate_reinstall_needed", *different, file=sys.stderr)
            return "gate_reinstall_needed"
        report["pointer"] = pointer(root)
        if report["pointer"] != commit or os.path.lexists(root / ".deploy-lock"):
            deployed = run(["bash", scripts / "deploy-main.sh", "--repo", repo, source])
            if deployed.returncode:
                reason = "host_busy" if os.path.lexists(root / ".deploy-lock") else "deploy_refused"
                print(
                    f"deploy-host: deploy-main.sh failed rc={deployed.returncode} reason={reason}",
                    file=sys.stderr,
                )
                return reason
        return verify(root, source)


def interrupted(signum, frame):
    raise KeyboardInterrupt


for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
    signal.signal(sig, interrupted)
try:
    report["reason"] = deploy()
except KeyboardInterrupt:
    print("deploy-host: interrupted", file=sys.stderr)
except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
    print(f"deploy-host: {type(exc).__name__}: {exc}", file=sys.stderr)
report["ok"] = report["reason"] == "ok"
if not report["ok"]:
    print(
        f"deploy-host: failed reason={report['reason']} commit={commit} pointer={report['pointer']}",
        file=sys.stderr,
    )
print(json.dumps(report, separators=(",", ":")))
sys.exit(0 if report["ok"] else 1)
PY
