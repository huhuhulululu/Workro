#!/bin/sh
exec python3 -I - "$@" <<'PY'
import contextlib, errno, json, os, pty, re, select, signal, subprocess, sys, time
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
interrupted = output_truncated = False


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
except OSError:
    if proc is not None:
        fail(AMBIGUOUS_SUBMIT, "could not read Claude CLI output; submit outcome unknown")
    fail(PRE_LAUNCH, "could not launch Claude CLI")
finally:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if master is not None:
        os.close(master)
    if not stop_group(proc):
        fail(1, "could not stop Claude CLI process group")
if len(ids) != 1:
    print_cli_tail(output, output_truncated)
    fail(AMBIGUOUS_SUBMIT, "no unique session ID; submit outcome unknown")
print(json.dumps(dict(ok=True, lane="claude-cloud", dispatch_id=ids.pop().decode(), branch=branch, url=None)))
PY
