#!/bin/sh
exec python3 -I - "$@" <<'PY'
import contextlib, errno, fcntl, json, os, pty, re, select, signal, subprocess, sys, time
from pathlib import Path


# 16: refused before the Claude CLI started (nothing submitted).
# 17: the CLI started, so a cloud submit may exist, but no unique session ID was read.
PRE_LAUNCH, AMBIGUOUS_SUBMIT = 16, 17


def fail(code, reason):
    print(f"claude-cloud: {reason}", file=sys.stderr)
    sys.exit(code)


home = Path(os.environ.get("HOME") or Path.home())
if "DISPATCH_CLAUDE_PAUSED" in os.environ or os.path.lexists(home / ".claude/state/claude-cloud-paused"):
    fail(16, "paused")
if len(sys.argv) != 5 or sys.argv[1] != "--spec-file" or sys.argv[3:] != ["--lane", "claude-cloud"]:
    fail(64, "expected --spec-file <absolute path> --lane claude-cloud")

try:
    spec_path = Path(sys.argv[2])
    if not spec_path.is_absolute() or not spec_path.is_file():
        raise ValueError
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    repo, model, sample, base, branch, goal, agent = (spec[key] for key in
        ("repo", "model", "sample", "base", "branch_out", "goal", "agent"))
    write = spec["write"]
    if (not all(isinstance(value, str) and value and "\0" not in value
                for value in (repo, model, sample, base, branch, goal, agent))
            or agent != "claude" or not re.fullmatch(r"[a-fA-F0-9]{40}", base) or not base.strip("0")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", branch)
            or branch.lower() in {"main", "master", "head"} or ".." in branch or branch.endswith(".")
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
            or not isinstance(write, list) or any(not isinstance(item, str) or not item or "\0" in item for item in write)):
        raise ValueError
except (OSError, ValueError, TypeError, KeyError):
    fail(64, "invalid spec")

try:
    raw_config_dir = os.environ.get("WORKRO_CONFIG_DIR")
    if raw_config_dir is None:
        config_dir = home / ".config/workro"
    else:
        if not raw_config_dir:
            raise ValueError
        config_dir = Path(raw_config_dir)
    if not config_dir.is_absolute() or not config_dir.is_dir():
        raise ValueError
    config = config_dir / "local-exec.json"
    if config.is_symlink() or not config.is_file():
        raise ValueError
    raw_checkout = json.loads(config.read_text(encoding="utf-8"))["repos"][repo]
    checkout = Path(raw_checkout)
    if raw_checkout != raw_checkout.strip() or not checkout.is_absolute():
        raise ValueError
    os.chdir(checkout)
except (OSError, ValueError, TypeError, KeyError):
    fail(16, "repository checkout unavailable")

env = {key: value for key, value in os.environ.items()
       if key.upper() not in {"CLAUDECODE", "CLAUDE_CONFIG_DIR", "BASH_ENV", "ENV", "ZDOTDIR"}
       and not key.upper().startswith(("ANTHROPIC_", "CLAUDE_CODE_"))}
env["SHELL"] = "/bin/sh"
identity = "Workro <noreply" + "@users.noreply.github.com>"
prompt = (f"Start branch {branch} at base commit {base} (a commit SHA, not a branch).\n"
          f"Write only these files: {json.dumps(write, ensure_ascii=False)}.\n"
          f"Commit with {identity} as both author and committer. "
          "End the commit message with the exact required attempt trailer in the goal.\n"
          f"Push only branch {branch}; never push main and do not open a PR.\n"
          f"真实样本：{sample}\n\nGoal:\n{goal}")
argv = ["claude", "--cloud", prompt]
if model.removesuffix("[1m]") in {"sonnet", "opus", "haiku", "opusplan"}:
    argv.extend(("--model", model))

session = re.compile(rb"(?:https://claude\.ai/code/|\bsession[ _-]?id[\"']?\s*[:=]\s*[\"']?)"
                     rb"([a-z0-9][a-z0-9._-]{0,127})(?=[^a-z0-9._-])", re.I)
ansi = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
terminal_escape = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)|" + ansi.pattern)
pem_block = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)", re.S)
credential_line = re.compile(
    r'''\b[A-Z_][A-Z0-9_]*\s*=|["'][A-Z_][A-Z0-9_]*["']\s*:'''
    r'''|(?i:\b(?:token|secret|password|passwd|private[ _-]?key|api[ _-]?key|access[ _-]?key|'''
    r'''auth(?:orization)?|credential|cookie|session[ _-]?id)["']?\s*[:=])'''
)
secret_shape = re.compile(
    r"(?i:\b(?:https?|ssh|git|ftp|sftp|file)://\S+|\b(?:bearer|basic|token)\s+[\w.+/=-]+)"
    r"|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|AIza)[\w-]+"
    r"|\beyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?"
    r"|[A-Za-z0-9_+/-]{32,}={0,2}"
)
proc, master, ids, output = None, None, set(), b""
interrupted = output_truncated = handed_off = False


def print_cli_tail(raw, truncated):
    if truncated:
        # The buffer may start inside a credential or terminal escape.
        raw = raw.partition(b"\n")[2]
    text = terminal_escape.sub(b"", raw).decode("utf-8", errors="replace")
    text = pem_block.sub("[redacted]", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines:
        print("claude-cloud: recent Claude CLI output", file=sys.stderr)
    for line in lines[-20:]:
        line = "".join(char for char in line if char.isprintable() or char == "\t")
        safe = "[redacted]" if credential_line.search(line) else secret_shape.sub("[redacted]", line)
        print(f"  {safe[:240]}", file=sys.stderr)


def stop_group(child):
    if child is None:
        return True
    pgid = child.pid
    for _ in range(2):
        child.poll()
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            if child.poll() is not None:
                return True
        except OSError:
            pass
        end = time.monotonic() + 0.5
        while time.monotonic() < end:
            if child.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=min(0.05, max(0.0, end - time.monotonic())))
            if child.poll() is not None:
                try:
                    os.killpg(pgid, 0)
                except ProcessLookupError:
                    return True
                except OSError:
                    pass
            time.sleep(0.01)
    if child.poll() is None:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _signalable(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _ps_bin():
    for candidate in ("/usr/bin/ps", "/bin/ps"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "ps"


def _ps_identity(pid):
    """Return (consulted, started). A ps blip is not consulted, so a live watch keeps waiting.
    A zombie or a missing pid is consulted with started None: the process has ended."""
    try:
        number = int(pid)
        if number <= 0:
            return True, None
        done = subprocess.run(
            [_ps_bin(), "-o", "stat=,lstart=", "-p", str(number)],
            capture_output=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        return False, None
    lines = [line.strip() for line in done.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        return True, None
    if done.returncode != 0:
        return False, None
    state, _, started = lines[-1].partition(" ")
    started = started.strip()
    if not state or state[:1] in {"Z", "X"} or not started:
        return True, None
    return True, started


def proc_start(pid):
    if _signalable(pid) is not True:
        return None
    consulted, started = _ps_identity(pid)
    return started if consulted else None


def proc_still(pid, started):
    alive = _signalable(pid)
    if alive is False:
        return False
    if alive is None:
        return True
    consulted, ident = _ps_identity(pid)
    if not consulted:
        return True
    return ident is not None and ident == started


def _close_other_fds(keep):
    try:
        limit = os.sysconf("SC_OPEN_MAX")
    except (OSError, ValueError):
        limit = 1024
    if not isinstance(limit, int) or limit <= 3 or limit > 8192:
        limit = 8192
    saved = sorted(fd for fd in keep if isinstance(fd, int) and 3 <= fd < limit)
    cursor = 3
    for fd in saved:
        if cursor < fd:
            os.closerange(cursor, fd)
        cursor = fd + 1
    if cursor < limit:
        os.closerange(cursor, limit)


def _drain_pty(fd):
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError as exc:
            # EAGAIN: nothing buffered. EIO: the slave is gone. Neither leaves the CLI blocked on a full PTY.
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EIO):
                return
            return
        if not chunk:
            return


def write_receipt(path, payload):
    try:
        if path.is_symlink():
            return False
        folder = path.parent
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
        tmp = path.with_name("." + path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


def session_receipt_path(raw, sid):
    if not isinstance(raw, str) or not raw or "\0" in raw or not raw.startswith("/"):
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", sid) or ".." in sid:
        return None
    root = Path(raw)
    if root.is_symlink() or not root.is_dir():
        return None
    dest = root / "claude_sessions" / f"{sid}.json"
    if dest.is_symlink() or dest.parent != root / "claude_sessions":
        return None
    return dest


def _watch_cli(read_fd, write_fd, master_fd, cli_pid, started, receipt, sid, branch):
    """Hold the PTY master open and drain it so CLI output cannot block or take EIO.
    Close that master, and every fd except the handshake pipe, once the CLI has ended."""
    try:
        os.close(read_fd)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        if write_fd < 3:
            moved = os.dup(write_fd)
            os.close(write_fd)
            write_fd = moved
        held = master_fd
        if isinstance(held, int) and 0 <= held < 3:
            moved = os.dup(held)
            os.close(held)
            held = moved
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        if devnull > 2:
            os.close(devnull)
        keep = [write_fd, held] if isinstance(held, int) else [write_fd]
        _close_other_fds(keep)
        if isinstance(held, int):
            # O_NONBLOCK is per open-file description. Set it only after fork so the parent's read stays blocking.
            flags = fcntl.fcntl(held, fcntl.F_GETFL)
            fcntl.fcntl(held, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        os.write(write_fd, b"1")
        os.close(write_fd)
        while True:
            if isinstance(held, int):
                _drain_pty(held)
            if not proc_still(cli_pid, started):
                break
            time.sleep(0.2)
        if isinstance(held, int):
            _drain_pty(held)
            os.close(held)
        write_receipt(receipt, {"status": "ended", "dispatch_id": sid, "branch": branch})
    finally:
        os._exit(0)


def arm_session(child, receipt, sid, branch, master_fd):
    """Leave the CLI running and flip the receipt to ended when that process is gone."""
    started = proc_start(child.pid)
    payload = {"status": "running", "dispatch_id": sid, "branch": branch}
    if started is None or not write_receipt(receipt, payload):
        return False
    try:
        read_fd, write_fd = os.pipe()
    except OSError:
        receipt.unlink(missing_ok=True)
        return False
    try:
        intermediate = os.fork()
    except OSError:
        os.close(read_fd)
        os.close(write_fd)
        receipt.unlink(missing_ok=True)
        return False
    if intermediate == 0:
        try:
            os.setsid()
            grandchild = os.fork()
        except OSError:
            os.close(write_fd)
            os._exit(1)
        if grandchild > 0:
            os.close(write_fd)
            try:
                ready = bool(select.select([read_fd], [], [], 1.0)[0])
                got = os.read(read_fd, 1) if ready else b""
            except OSError:
                got = b""
            os._exit(0 if got == b"1" else 1)
        _watch_cli(read_fd, write_fd, master_fd, child.pid, started, receipt, sid, branch)
    os.close(write_fd)
    os.close(read_fd)
    try:
        _done, status = os.waitpid(intermediate, 0)
    except OSError:
        receipt.unlink(missing_ok=True)
        return False
    if status != 0:
        receipt.unlink(missing_ok=True)
        return False
    return True


def stop(*_):
    global interrupted
    interrupted = True
    if proc is not None:
        sys.exit(AMBIGUOUS_SUBMIT)


signal.signal(signal.SIGTERM, stop)
try:
    master, slave = pty.openpty()
    try:
        if interrupted:
            sys.exit(PRE_LAUNCH)
        proc = subprocess.Popen(argv, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    finally:
        os.close(slave)
    if interrupted:
        sys.exit(AMBIGUOUS_SUBMIT)
    deadline = time.monotonic() + 45
    while (remaining := deadline - time.monotonic()) > 0 and select.select([master], [], [], remaining)[0]:
        try:
            chunk = os.read(master, 8192)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            chunk = b""
        output_truncated |= len(output) > 8192
        output = output[-8192:] + chunk
        visible = ansi.sub(b" ", output)
        if not chunk:
            visible += b"\n"
        ids = {token.rstrip(b".") for token in session.findall(visible)
               if b".." not in token}
        if ids or not chunk:
            break
    if len(ids) == 1:
        sid = next(iter(ids)).decode()
        receipt = session_receipt_path(os.environ.get("WORKRO_STATE_DIR"), sid)
        if receipt is not None and proc is not None and arm_session(proc, receipt, sid, branch, master):
            handed_off = True
            if master is not None:
                os.close(master)
                master = None
            print(json.dumps(dict(ok=True, lane="claude-cloud", dispatch_id=sid, branch=branch, url=None)))
            sys.exit(0)
except OSError:
    if proc is not None:
        fail(AMBIGUOUS_SUBMIT, "could not read Claude CLI output; submit outcome unknown")
    fail(PRE_LAUNCH, "could not launch Claude CLI")
finally:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if master is not None:
        os.close(master)
    if not handed_off and not stop_group(proc):
        fail(1, "could not stop Claude CLI process group")
if len(ids) != 1:
    print_cli_tail(output, output_truncated)
    fail(AMBIGUOUS_SUBMIT, "no unique session ID; submit outcome unknown")
print(json.dumps(dict(ok=True, lane="claude-cloud", dispatch_id=ids.pop().decode(), branch=branch, url=None)))
PY
