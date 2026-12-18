#!/usr/bin/env bash
# usage: launch-wait.sh <state-dir> <runner-pid> <log-file> [wait-seconds]
#   Waits up to [wait-seconds] (default 90) for the first "route" row in
#   <state-dir>/ledger.jsonl or for <runner-pid> to exit, and prints one line:
#     exit 0: ROUTED node=... placement=... lane=... agent=... model=... effort=...
#     exit 3: RUNNER EXITED: <first refusal line from log-file>
#     exit 4: NO ROUTE within <wait-seconds>s (runner <runner-pid> still alive)[; last log: <line>]
set -u

if [ "$#" -lt 3 ] || [ "$#" -gt 4 ] || [ -z "${1:-}" ] || [ -z "${2:-}" ] || [ -z "${3:-}" ]; then
  echo "launch-wait: usage: launch-wait.sh <state-dir> <runner-pid> <log-file> [wait-seconds]" >&2
  exit 2
fi

ST="$1"
P="$2"
LOG="$3"
if [ "$#" -eq 4 ]; then
  BOUND="$4"
else
  BOUND="90"
fi

case "$P" in
  ''|0*|*[!0-9]*)
    echo "launch-wait: invalid runner pid: $P" >&2
    exit 2
    ;;
esac

python3 -I -B - "$ST" "$P" "$LOG" "$BOUND" <<'PY'
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time

state_dir, pid_raw, log_path, bound_raw = sys.argv[1:5]

if not re.fullmatch(r"[1-9][0-9]*", pid_raw):
    sys.stderr.write(f"launch-wait: invalid runner pid: {pid_raw}\n")
    sys.exit(2)
pid = int(pid_raw)

if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", bound_raw):
    sys.stderr.write(f"launch-wait: invalid wait bound: {bound_raw}\n")
    sys.exit(2)
bound_seconds = float(bound_raw)
if not math.isfinite(bound_seconds) or bound_seconds < 0:
    sys.stderr.write(f"launch-wait: invalid wait bound: {bound_raw}\n")
    sys.exit(2)

ledger_path = os.path.join(state_dir, "ledger.jsonl")
_ADVISORY_RE = re.compile(
    r"^(?:companion-test\b|(?![^:;]*\b(?:workro-run|preflight|error|fail(?:ed|ure)?|refus\w*)\b)[^:;]*\badvisory\s*[:;])",
    re.IGNORECASE,
)
_REFUSAL_RE = re.compile(r"workro-run:|preflight|error|refus", re.IGNORECASE)
# F1: after the deadline only this many trailing bytes of the runner log are
# read, so NO ROUTE is printed within the bound plus a small fixed margin.
LOG_TAIL_BYTES = 65536
# F2: refusal lines longer than this keep their start and end around "...".
REFUSAL_MAX_CHARS = 240
REFUSAL_HEAD_CHARS = 120
_PS_BIN = next(
    (p for p in ("/bin/ps", "/usr/bin/ps") if os.path.isfile(p) and os.access(p, os.X_OK)),
    shutil.which("ps"),
)


def _is_regular_file(path: str) -> bool:
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def find_first_route(path: str):
    if not _is_regular_file(path):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "route":
                    return obj
    except OSError:
        return None
    return None


def format_routed(ev: dict) -> str:
    parts = ["ROUTED"]
    for key in ("node", "placement", "lane", "agent", "model", "effort"):
        val = ev.get(key)
        text = "None" if val is None else " ".join(str(val).split())
        parts.append(f"{key}={text}")
    return " ".join(parts)


def _kill_zero_missing(target_pid: int) -> bool:
    try:
        os.kill(target_pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _process_state_dead(target_pid: int) -> bool:
    proc_stat = f"/proc/{target_pid}/stat"
    try:
        with open(proc_stat, encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    except FileNotFoundError:
        if os.path.isdir("/proc"):
            return _kill_zero_missing(target_pid)
    except OSError:
        pass
    else:
        rparen = data.rfind(")")
        if rparen != -1:
            rest = data[rparen + 1 :].lstrip()
            return bool(rest) and rest[0] in ("Z", "X", "x")
        return False

    if not _PS_BIN:
        return False
    try:
        cp = subprocess.run(
            [_PS_BIN, "-o", "state=", "-p", str(target_pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if cp.returncode != 0:
        return _kill_zero_missing(target_pid)
    st = cp.stdout.strip()
    if not st:
        return _kill_zero_missing(target_pid)
    return st[0] in ("Z", "X", "x")


def pid_alive(target_pid: int) -> bool:
    try:
        os.kill(target_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return not _process_state_dead(target_pid)


def shorten_keep_end(text: str, limit: int = REFUSAL_MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    marker = " ... "
    head = text[:REFUSAL_HEAD_CHARS].rstrip()
    tail_len = limit - len(head) - len(marker)
    return f"{head}{marker}{text[-tail_len:].lstrip()}"


def first_refusal_line(path: str) -> str:
    if not _is_regular_file(path):
        return "(no log output)"
    fallback = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                cleaned = " ".join(raw.split())
                if not cleaned or _ADVISORY_RE.search(cleaned):
                    continue
                if not fallback:
                    fallback = cleaned
                if _REFUSAL_RE.search(cleaned):
                    return shorten_keep_end(cleaned)
    except OSError:
        return "(no log output)"
    return shorten_keep_end(fallback) if fallback else "(no refusal line in log)"


def last_log_line(path: str) -> str:
    if not _is_regular_file(path):
        return ""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - LOG_TAIL_BYTES)
            fh.seek(start)
            data = fh.read(LOG_TAIL_BYTES)
    except OSError:
        return ""
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        # The first line of a mid-file tail is likely partial; drop it.
        lines = lines[1:]
    for raw in reversed(lines):
        cleaned = " ".join(raw.split())
        if cleaned:
            return cleaned[:200]
    return ""


deadline = time.monotonic() + bound_seconds
while True:
    route_row = find_first_route(ledger_path)
    if route_row is not None:
        print(format_routed(route_row))
        sys.exit(0)
    if not pid_alive(pid):
        route_row = find_first_route(ledger_path)
        if route_row is not None:
            print(format_routed(route_row))
            sys.exit(0)
        print(f"RUNNER EXITED: {first_refusal_line(log_path)}")
        sys.exit(3)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        break
    time.sleep(min(0.2, remaining))

route_row = find_first_route(ledger_path)
if route_row is not None:
    print(format_routed(route_row))
    sys.exit(0)
if not pid_alive(pid):
    route_row = find_first_route(ledger_path)
    if route_row is not None:
        print(format_routed(route_row))
        sys.exit(0)
    print(f"RUNNER EXITED: {first_refusal_line(log_path)}")
    sys.exit(3)

tail = last_log_line(log_path)
if tail:
    print(f"NO ROUTE within {bound_raw}s (runner {pid} still alive); last log: {tail}")
else:
    print(f"NO ROUTE within {bound_raw}s (runner {pid} still alive)")
sys.exit(4)
PY
