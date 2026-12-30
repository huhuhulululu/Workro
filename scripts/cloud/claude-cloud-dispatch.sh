#!/bin/sh
exec python3 -I - "$@" <<'PY'
import contextlib, errno, fcntl, json, os, pty, re, select, signal, socket, stat, subprocess, sys, time
from pathlib import Path


# 16: refused before the Claude CLI started, or the CLI stood at its question
#     whether to trust the folder (nothing submitted in either case).
# 17: the CLI started, but dispatch could not confirm the session handoff.
PRE_LAUNCH, AMBIGUOUS_SUBMIT = 16, 17


def fail(code, reason):
    print(f"claude-cloud: {reason}", file=sys.stderr)
    sys.exit(code)


_CLAUDE_ALIASES = frozenset({"sonnet", "opus", "haiku", "opusplan"})
_CLAUDE_FULL_MODEL_RE = re.compile(r"\Aclaude-[a-z0-9][a-z0-9._-]{0,127}(?:\[1m\])?\Z", re.ASCII)


def _valid_claude_model(value):
    if any(ch.isspace() for ch in value) or ".." in value or "fast" in value.lower():
        return False
    return value.removesuffix("[1m]") in _CLAUDE_ALIASES or bool(_CLAUDE_FULL_MODEL_RE.fullmatch(value))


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
    # Refuse every bad model string here, also an empty one or one with NUL, before the general spec check.
    if isinstance(model, str) and not _valid_claude_model(model):
        fail(PRE_LAUNCH, f"invalid model: {model}")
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
    local_exec_cfg = json.loads(config.read_text(encoding="utf-8"))
    raw_checkout = local_exec_cfg["repos"][repo]
    checkout = Path(raw_checkout)
    if raw_checkout != raw_checkout.strip() or not checkout.is_absolute():
        raise ValueError
    os.chdir(checkout)
except (OSError, ValueError, TypeError, KeyError):
    fail(16, "repository checkout unavailable")

_IDENTITY_NAME_BANNED = frozenset("<>\"'`$;\\")
_IDENTITY_EMAIL_RE = re.compile(r"\A[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\Z", re.ASCII)


def _resolve_neutral_identity(cfg):
    default_name = "Workro"
    default_email = "@".join(("noreply", "users.noreply.github.com"))
    claude_cfg = cfg.get("claude_cloud") if isinstance(cfg, dict) else None
    raw = claude_cfg.get("worker_identity") if isinstance(claude_cfg, dict) else None
    if raw is None:
        return default_name, default_email
    if type(raw) is not dict or set(raw) != {"name", "email"}:
        fail(PRE_LAUNCH, "invalid worker_identity")
    name, email = raw.get("name"), raw.get("email")
    if (type(name) is not str or not name or name != name.strip() or len(name) > 120
            or any(ch in _IDENTITY_NAME_BANNED or ord(ch) < 32 or ord(ch) == 127 for ch in name)):
        fail(PRE_LAUNCH, "invalid worker_identity name")
    if (type(email) is not str or not email or email != email.strip() or len(email) > 254
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in email)
            or not _IDENTITY_EMAIL_RE.fullmatch(email)):
        fail(PRE_LAUNCH, "invalid worker_identity email")
    return name, email


identity_name, identity_email = _resolve_neutral_identity(local_exec_cfg)
env = {key: value for key, value in os.environ.items()
       if key.upper() not in {"CLAUDECODE", "CLAUDE_CONFIG_DIR", "BASH_ENV", "ENV", "ZDOTDIR", "EMAIL"}
       and not key.upper().startswith(("ANTHROPIC_", "CLAUDE_CODE_"))}
env["SHELL"] = "/bin/sh"
env["GIT_AUTHOR_NAME"] = identity_name
env["GIT_AUTHOR_EMAIL"] = identity_email
env["GIT_COMMITTER_NAME"] = identity_name
env["GIT_COMMITTER_EMAIL"] = identity_email
identity = f"{identity_name} <{identity_email}>"
prompt = (f"Start branch {branch} at base commit {base} (a commit SHA, not a branch).\n"
          "Run these commands first, from the repository root, before any edit:\n"
          f"1. git fetch origin {base}\n"
          "   If the server refuses to fetch a bare SHA, run instead: "
          "git fetch origin 'refs/heads/workro/*:refs/remotes/origin/workro/*'\n"
          f"2. git checkout -B {branch} {base}\n"
          f"3. test \"$(git rev-parse HEAD)\" = {base}\n"
          f"If git rev-parse HEAD does not equal {base}, stop without pushing and report the mismatch; "
          "do not build the branch on any other commit.\n"
          f"Write only these files: {json.dumps(write, ensure_ascii=False)}.\n"
          f"Commit with {identity} as both author and committer: "
          f'configure git before committing (`git config user.name "{identity_name}" && '
          f'git config user.email "{identity_email}"`) and commit with '
          f'`git -c user.name="{identity_name}" -c user.email="{identity_email}"` '
          f'(or `GIT_AUTHOR_NAME="{identity_name}" GIT_AUTHOR_EMAIL="{identity_email}" '
          f'GIT_COMMITTER_NAME="{identity_name}" GIT_COMMITTER_EMAIL="{identity_email}"`). '
          f"Verify `git log --format='%an <%ae> | %cn <%ce>' {base}..HEAD` shows only `{identity}` before pushing. "
          "NEVER add `Co-Authored-By:` or `Claude-Session:` trailers, URLs, or any personal name or email to commit messages. "
          "End the commit message with the exact required attempt trailer in the goal.\n"
          f"Push only branch {branch}; never push main and do not open a PR.\n"
          f"真实样本：{sample}\n\nGoal:\n{goal}")
argv = ["claude", "--cloud", prompt, "--model", model]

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
interrupted = output_truncated = preserve_cli = False


def at_folder_question(raw, order):
    """Say whether the CLI waits at its folder question. An order with these words may be echoed."""
    def normalize(data):
        # Strip Unicode whitespace but preserve the byte count even for partial UTF-8 from the PTY.
        text = terminal_escape.sub(b"", data).decode("utf-8", errors="surrogateescape")
        return "".join(text.split()).encode("utf-8", errors="surrogateescape")

    shown, asked = normalize(raw), normalize(os.fsencode(order))
    _, answer, rest = shown.rpartition(b"Yes,Itrustthisfolder")
    return bool(answer) and b"No,exit" in shown and len(rest) < 100 and answer not in asked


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
    """Return (known, start time). A zombie has a known identity with no start time."""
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
    if done.stderr:
        return False, None
    try:
        lines = [line.strip() for line in done.stdout.decode("utf-8").splitlines() if line.strip()]
    except UnicodeDecodeError:
        return False, None
    if not lines or done.returncode != 0:
        return False, None
    state, *started = lines[-1].split(None, 1)
    if state[:1] in {"Z", "X"}:
        return True, None
    return (True, started[0]) if started else (False, None)


def proc_start(pid):
    if _signalable(pid) is not True:
        return None
    consulted, started = _ps_identity(pid)
    return started if consulted else None


def proc_still(pid, started):
    """Check liveness and retain the first readable start time for PID reuse checks."""
    alive = _signalable(pid)
    if alive is not True:
        return alive is None, started
    consulted, ident = _ps_identity(pid)
    if not consulted:
        return True, started
    return ident is not None and (started is None or ident == started), ident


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
            # EAGAIN means the slave is still open with no buffered output. EIO means it closed.
            return exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK)
        if not chunk:
            return False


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


def _watch_cli(handshake, master_fd, cli_pid, started, receipt, sid, branch):
    """Drain CLI output and update the receipt after the parent accepts the handoff."""
    try:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        if handshake is not None and handshake.fileno() < 3:
            moved = handshake.dup()
            handshake.close()
            handshake = moved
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
        keep = [held]
        if handshake is not None:
            keep.append(handshake.fileno())
        _close_other_fds(keep)
        if isinstance(held, int):
            # The parent has finished reading. Both descriptors share the nonblocking flag.
            flags = fcntl.fcntl(held, fcntl.F_GETFL)
            fcntl.fcntl(held, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        accepted = False
        if handshake is not None:
            with handshake, contextlib.suppress(OSError):
                handshake.sendall(b"1")
                accepted = handshake.recv(1) == b"1"
        while True:
            pty_open = isinstance(held, int) and _drain_pty(held)
            if accepted:
                alive, started = proc_still(cli_pid, started)
            else:
                alive = pty_open
            if not alive:
                break
            time.sleep(0.2)
        if isinstance(held, int):
            _drain_pty(held)
            os.close(held)
        if accepted:
            write_receipt(receipt, {"status": "ended", "dispatch_id": sid, "branch": branch})
    finally:
        os._exit(0)


def _watcher_wait_fd():
    """A caller can pass an inherited pipe write FD in WORKRO_CLAUDE_WATCHER_FD.

    After dispatch returns, close the caller's write end and read the pipe to EOF.
    This waits for any watcher, including a drain-only watcher, to be reaped.
    The pipe carries no data. Use a fresh pipe per dispatch.
    """
    try:
        fd = int(os.environ.get("WORKRO_CLAUDE_WATCHER_FD", ""))
        if (fd >= 3 and stat.S_ISFIFO(os.fstat(fd).st_mode)
                and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY):
            return fd
    except (OSError, OverflowError, ValueError):
        pass
    return None


def _detach_watcher(parent_socket, watcher_socket, master_fd, cli_pid, started, receipt, sid, branch, wait_fd):
    launch_read = launch_write = None
    try:
        if wait_fd is not None:
            launch_read, launch_write = os.pipe()
        intermediate = os.fork()
    except OSError:
        if launch_read is not None:
            os.close(launch_read)
            os.close(launch_write)
        return False
    if intermediate == 0:
        try:
            if launch_read is not None:
                os.close(launch_read)
            if parent_socket is not None:
                parent_socket.close()
            os.setsid()
            grandchild = os.fork()
        except OSError:
            os._exit(1)
        if grandchild > 0:
            if launch_write is not None:
                # Release dispatch after the fork. Keep the caller's pipe open until waitpid.
                with contextlib.suppress(OSError):
                    os.write(launch_write, b"1")
                if watcher_socket is not None:
                    watcher_socket.close()
                os.close(master_fd)
                os.closerange(0, 3)
                _close_other_fds([wait_fd])
                os.waitpid(grandchild, 0)
            os._exit(0)
        if launch_write is not None:
            os.close(launch_write)
            os.close(wait_fd)
        _watch_cli(watcher_socket, master_fd, cli_pid, started, receipt, sid, branch)
    if launch_write is not None:
        os.close(launch_write)
        try:
            if os.read(launch_read, 1) == b"1":
                return True
        finally:
            os.close(launch_read)
    try:
        _done, status = os.waitpid(intermediate, 0)
    except OSError:
        return False
    return status == 0


def arm_session(child, receipt, sid, branch, master_fd):
    """Arm the receipt and hand over the PTY, or try to drain it without a receipt."""
    wait_fd = _watcher_wait_fd()
    watcher_started = False
    try:
        started = proc_start(child.pid)
        payload = {"status": "running", "dispatch_id": sid, "branch": branch}
        if child.poll() is not None:
            payload["status"] = "ended"
            return write_receipt(receipt, payload)
        if not write_receipt(receipt, payload):
            return False
        accepted = False
        try:
            parent_socket, watcher_socket = socket.socketpair()
            with parent_socket, watcher_socket:
                watcher_started = _detach_watcher(
                    parent_socket, watcher_socket, master_fd, child.pid, started, receipt, sid, branch, wait_fd,
                )
                watcher_socket.close()
                if not watcher_started or not select.select([parent_socket], [], [], 1.0)[0]:
                    return False
                if parent_socket.recv(1) != b"1":
                    return False
                # A late watcher cannot update the receipt without this acknowledgement.
                parent_socket.sendall(b"1")
                accepted = True
                return True
        finally:
            if not accepted:
                receipt.unlink(missing_ok=True)
    except OSError:
        return False
    finally:
        if not watcher_started and child.poll() is None:
            _detach_watcher(None, None, master_fd, child.pid, None, None, sid, branch, wait_fd)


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
        if receipt is not None:
            preserve_cli = True
            if not arm_session(proc, receipt, sid, branch, master):
                fail(AMBIGUOUS_SUBMIT, "could not arm Claude session receipt; submit outcome unknown")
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
    if not preserve_cli and not stop_group(proc):
        fail(1, "could not stop Claude CLI process group")
if not ids and at_folder_question(output, prompt):
    fail(PRE_LAUNCH, "folder not trusted yet; a person must open the checkout once with the Claude CLI")
if len(ids) != 1:
    print_cli_tail(output, output_truncated)
    fail(AMBIGUOUS_SUBMIT, "no unique session ID; submit outcome unknown")
print(json.dumps(dict(ok=True, lane="claude-cloud", dispatch_id=ids.pop().decode(), branch=branch, url=None)))
PY
