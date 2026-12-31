#!/usr/bin/env bash
# Start, stop, inspect, and smoke-test the loopback-only live board.
# Defaults come from WORKRO_CONFIG_DIR/live-board.json; a missing or invalid file stops every command.
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd -P)
SERVER_SCRIPT=${LIVE_BOARD_SERVER_SCRIPT:-$SCRIPT_DIR/live_board_server.py}

OPT_HOST=${LIVE_BOARD_HOST:-}
OPT_PORT=${LIVE_BOARD_PORT:-}
OPT_STATE_DIR=${LIVE_BOARD_STATE_DIR:-}
WORKRO_CONFIG=${LIVE_BOARD_WORKRO_CONFIG:-}
ROUTING_WRITE=0
case "${LIVE_BOARD_ENABLE_ROUTING_WRITE:-}" in 1|true|yes) ROUTING_WRITE=1 ;; esac
EPHEMERAL=0
LOCK_HELD=0
EPH_DIR=""
EPH_PID=""

usage() {
  cat <<'USAGE'
Usage: live-board-ctl.sh <start|stop|restart|status|smoke|print-plist> [options]

Options:
  --host HOST               loopback bind host (127.0.0.1, ::1, or localhost)
  --port PORT               TCP port, 1..65535
  --state-dir DIR           directory for server.pid, server.log, and the control lock
  --workro-config DIR       config directory holding live-board.json
  --enable-routing-write    serve the routing config API (off by default)
  --disable-routing-write   keep the routing config API off
  --ephemeral               smoke only: test a throwaway server on a free port, then clean up
  -h, --help                show this help

Environment: LIVE_BOARD_HOST, LIVE_BOARD_PORT, LIVE_BOARD_STATE_DIR, LIVE_BOARD_WORKRO_CONFIG,
LIVE_BOARD_ENABLE_ROUTING_WRITE, LIVE_BOARD_SERVER_SCRIPT. Options win over the environment,
which wins over live-board.json.
USAGE
}

die() {
  echo "live-board-ctl: $*" >&2
  exit 1
}

cleanup() {
  if [ -n "$EPH_PID" ]; then
    kill "$EPH_PID" 2>/dev/null || true
    wait "$EPH_PID" 2>/dev/null || true
  fi
  if [ -n "$EPH_DIR" ]; then
    rm -rf "$EPH_DIR"
  fi
  if [ "$LOCK_HELD" = 1 ]; then
    rm -rf "$STATE_DIR/ctl.lock"
  fi
  { exec 9<&-; } 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

load_config() {
  local out
  out=$(python3 -I -B -c '
import sys
sys.path.insert(0, sys.argv[1])
from workro import ops_config
try:
    cfg = ops_config.load_live_board_config(config_dir=sys.argv[2] or None)
except ops_config.OpsConfigError as exc:
    sys.stderr.write("live-board-ctl: config rejected: %s\n" % exc)
    sys.exit(2)
except Exception:
    sys.stderr.write("live-board-ctl: config could not be loaded\n")
    sys.exit(2)
for key in ("bind_host", "port", "state_dir", "launchd_label"):
    print(cfg[key])
' "$REPO_ROOT/src" "$WORKRO_CONFIG") || exit 2
  local cfg_host cfg_port cfg_state
  { IFS= read -r cfg_host; IFS= read -r cfg_port; IFS= read -r cfg_state; IFS= read -r LABEL; } <<EOF
$out
EOF
  HOST=${OPT_HOST:-$cfg_host}
  PORT=${OPT_PORT:-$cfg_port}
  STATE_DIR=${OPT_STATE_DIR:-$cfg_state}
  case "$HOST" in
    127.0.0.1|::1|localhost) ;;
    *) die "--host must be a loopback address" ;;
  esac
  case "$PORT" in
    ''|*[!0-9]*|0*) die "--port must be an integer in 1..65535" ;;
  esac
  if [ "${#PORT}" -gt 5 ] || [ "$PORT" -gt 65535 ]; then
    die "--port must be an integer in 1..65535"
  fi
  case "$STATE_DIR" in
    /*) ;;
    *) die "--state-dir must be an absolute path" ;;
  esac
  PID_FILE=$STATE_DIR/server.pid
  LOG_FILE=$STATE_DIR/server.log
}

url_host() {
  if [ "$1" = "::1" ]; then echo "[::1]"; else echo "$1"; fi
}

healthy() {
  python3 -I -B - "http://$(url_host "$1"):$2/api/health" <<'PY' >/dev/null 2>&1
import json, sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=2) as response:
    sys.exit(0 if json.load(response).get("ok") is True else 1)
PY
}

wait_healthy() {
  local pid=$1 host=$2 port=$3 tries=0 max_tries=50
  case "${LIVE_BOARD_HEALTH_MAX_TRIES:-}" in
    ''|0*|*[!0-9]*) ;;
    *)
      if [ "${LIVE_BOARD_HEALTH_MAX_TRIES}" -le 200 ]; then
        max_tries=${LIVE_BOARD_HEALTH_MAX_TRIES}
      fi
      ;;
  esac
  while [ "$tries" -lt "$max_tries" ]; do
    if [ -n "$pid" ]; then
      kill -0 "$pid" 2>/dev/null || return 1
    fi
    if healthy "$host" "$port"; then return 0; fi
    tries=$((tries + 1))
    sleep 0.2
  done
  return 1
}

# ---------------------------------------------------------------------------
# State directory, lock, and pid file
# ---------------------------------------------------------------------------

ensure_state_dir() {
  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"
}

pid_alive() {
  kill -0 "$1" 2>/dev/null || return 1
  case "$(ps -o stat= -p "$1" 2>/dev/null | tr -d '[:space:]')" in
    ''|Z*) return 1 ;;
  esac
  return 0
}

ctl_lock_is_empty_stale() {
  python3 -I -B - "$1" <<'PY'
import os, stat, sys

lock_dir = sys.argv[1]
try:
    lst = os.lstat(lock_dir)
    if not stat.S_ISDIR(lst.st_mode) or lst.st_uid != os.getuid():
        sys.exit(1)
    entries = os.listdir(lock_dir)
    if entries == []:
        sys.exit(0)
    if entries == ["pid"]:
        pid_path = os.path.join(lock_dir, "pid")
        pst = os.lstat(pid_path)
        if not stat.S_ISREG(pst.st_mode) or pst.st_uid != os.getuid():
            sys.exit(1)
        fd = os.open(pid_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            raw = os.read(fd, 32).decode("ascii", errors="strict").strip()
        finally:
            os.close(fd)
        sys.exit(0 if raw == "" else 1)
    sys.exit(1)
except (OSError, UnicodeDecodeError):
    sys.exit(1)
PY
}

acquire_lock() {
  [ "$LOCK_HELD" = 1 ] && return 0
  # Keep the directory inode locked across stale-owner checks, replacement and EXIT cleanup.
  exec 9<"$STATE_DIR"
  python3 -I -B -c '
import fcntl, signal
signal.alarm(10)
fcntl.flock(9, fcntl.LOCK_EX)
' || { { exec 9<&-; } 2>/dev/null || true; die "could not lock state directory"; }
  local lock=$STATE_DIR/ctl.lock tries=0 owner
  while ! mkdir -m 700 "$lock" 2>/dev/null; do
    if [ -L "$lock" ] || [ ! -d "$lock" ]; then
      die "invalid lock path in state directory"
    fi
    if ctl_lock_is_empty_stale "$lock"; then
      # Exclusive flock(9) is held on STATE_DIR; an empty lock dir or 0-byte pid cannot have a live holder.
      rm -rf "$lock"
      continue
    fi
    owner=$(cat "$lock/pid" 2>/dev/null || true)
    case "$owner" in
      ''|*[!0-9]*) ;;
      *)
        # A holder that no longer exists left the lock behind.
        if ! pid_alive "$owner"; then
          rm -rf "$lock"
          continue
        fi
        ;;
    esac
    tries=$((tries + 1))
    [ "$tries" -gt 50 ] && die "another live-board-ctl holds the lock"
    sleep 0.2
  done
  LOCK_HELD=1
  echo "$$" >"$lock/pid"
  chmod 600 "$lock/pid"
}

pid_lstart() {
  ps -ww -o lstart= -p "$1" 2>/dev/null | tr -s ' ' | sed 's/^ //;s/ $//'
}

# Print the recorded pid only when it is still our server: same script, same port, same start time.
verified_pid() {
  local pid port lstart
  [ -f "$PID_FILE" ] || return 1
  { IFS= read -r pid; IFS= read -r port; IFS= read -r lstart; } <"$PID_FILE" || return 1
  case "$pid" in ''|0*|*[!0-9]*) return 1 ;; esac
  case "$port" in ''|0*|*[!0-9]*) return 1 ;; esac
  # ps flattens argv, so a space inside a filename cannot be distinguished from a separator.
  python3 -I -B - "$pid" "$port" <<'PY' 2>/dev/null || return 1
import os, sys

pid, port = map(int, sys.argv[1:])
if not (0 < pid < 2**31 and 0 < port <= 65535):
    sys.exit(1)
if sys.platform == "darwin":
    import ctypes as c
    # KERN_PROCARGS2 contains argc, the executable path, padding, then NUL-separated arguments.
    mib = (c.c_int * 3)(1, 49, pid)
    size = c.c_size_t(os.sysconf("SC_ARG_MAX"))
    buf = bytearray(size.value)
    data = (c.c_char * len(buf)).from_buffer(buf)
    if c.CDLL(None).sysctl(mib, 3, data, c.byref(size), None, 0):
        sys.exit(1)
    argc = c.c_int.from_buffer(buf).value
    start = buf.index(0, c.sizeof(c.c_int), size.value) + 1
    while start < size.value and buf[start] == 0:
        start += 1
    argv = []
    for _ in range(argc):
        end = buf.index(0, start, size.value)
        argv.append(bytes(buf[start:end]))
        start = end + 1
elif sys.platform.startswith("linux"):
    with open(f"/proc/{pid}/cmdline", "rb") as stream:
        argv = stream.read().split(b"\0")
else:
    sys.exit(1)

args = argv[1:]
while args and args[0] in (b"-I", b"-B"):
    args.pop(0)
if not args or os.path.basename(args[0]) != b"live_board_server.py" or args.count(b"--port") != 1:
    sys.exit(1)
i = args.index(b"--port") + 1
sys.exit(i >= len(args) or args[i] != str(port).encode())
PY
  [ -n "$lstart" ] && [ "$(pid_lstart "$pid")" = "$lstart" ] || return 1
  echo "$pid"
}

launchd_label_loaded() {
  command -v launchctl >/dev/null 2>&1 || return 1
  launchctl list "$LABEL" >/dev/null 2>&1
}

detect_launchd_pid() {
  command -v launchctl >/dev/null 2>&1 || return 1
  local pid
  pid=$(launchctl list "$LABEL" 2>/dev/null | sed -n 's/^[[:space:]]*"PID" = \([0-9][0-9]*\);$/\1/p')
  [ -n "$pid" ] || return 1
  echo "$pid"
}

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

cmd_start() {
  local pid
  ensure_state_dir
  acquire_lock
  if pid=$(verified_pid); then
    echo "already running pid=$pid port=$PORT"
    return 0
  fi
  if pid=$(detect_launchd_pid); then
    echo "already running under launchd pid=$pid"
    return 0
  fi
  rm -f "$PID_FILE"
  touch "$LOG_FILE"
  chmod 600 "$LOG_FILE"
  local args=(python3 -I -B "$SERVER_SCRIPT" --host "$HOST" --port "$PORT")
  [ -n "$WORKRO_CONFIG" ] && args+=(--workro-config "$WORKRO_CONFIG")
  [ "$ROUTING_WRITE" = 1 ] && args+=(--enable-routing-write)
  nohup "${args[@]}" 9<&- >>"$LOG_FILE" 2>&1 </dev/null &
  pid=$!
  if ! wait_healthy "$pid" "$HOST" "$PORT"; then
    kill "$pid" 2>/dev/null || true
    die "server did not become healthy; see server.log in the state directory"
  fi
  printf '%s\n%s\n%s\n' "$pid" "$PORT" "$(pid_lstart "$pid")" >"$PID_FILE"
  chmod 600 "$PID_FILE"
  echo "started pid=$pid port=$PORT"
}

cmd_stop() {
  local pid uid target tries=0
  ensure_state_dir
  acquire_lock
  if [ -f "$PID_FILE" ]; then
    if pid=$(verified_pid); then
      kill -TERM "$pid" 2>/dev/null || true
      while pid_alive "$pid" && [ "$tries" -lt 50 ]; do
        tries=$((tries + 1))
        sleep 0.2
      done
      if pid=$(verified_pid); then
        kill -KILL "$pid" 2>/dev/null || true
        tries=0
        while pid_alive "$pid" && [ "$tries" -lt 25 ]; do
          tries=$((tries + 1))
          sleep 0.1
        done
        if pid=$(verified_pid); then
          die "server pid=$pid did not exit after SIGKILL"
        fi
      fi
      rm -f "$PID_FILE"
      echo "stopped"
      return 0
    fi
    rm -f "$PID_FILE"
    if ! launchd_label_loaded; then
      echo "pid file did not match a running live-board server; no signal sent"
      return 0
    fi
  elif ! launchd_label_loaded; then
    echo "not running"
    return 0
  fi
  uid=$(id -u)
  target="gui/${uid}/${LABEL}"
  pid=$(detect_launchd_pid || true)
  if ! launchctl bootout "$target" 9<&-; then
    if launchd_label_loaded; then
      launchctl remove "$LABEL" 9<&- || die "launchctl bootout failed for ${target}"
    fi
  fi
  tries=0
  while [ "$tries" -lt 25 ] && { launchd_label_loaded || { [ -n "$pid" ] && pid_alive "$pid"; }; }; do
    tries=$((tries + 1))
    sleep 0.2
  done
  if launchd_label_loaded; then
    die "launchd service ${LABEL} still loaded after bootout"
  fi
  echo "stopped under launchd label=$LABEL"
}

cmd_restart() {
  local pid uid target new_pid tries=0 old_alive=0 launchctl_bin
  ensure_state_dir
  acquire_lock
  if ! verified_pid >/dev/null 2>&1 && { pid=$(detect_launchd_pid) || { pid=""; launchd_label_loaded; }; }; then
    rm -f "$PID_FILE"
    uid=$(id -u)
    target="gui/${uid}/${LABEL}"
    launchctl_bin=$(command -v launchctl || true)
    if [ -n "$pid" ] && pid_alive "$pid"; then
      old_alive=1
    fi
    launchctl kickstart -k "$target" 9<&- || die "launchctl kickstart -k failed for ${target}"
    new_pid=$(detect_launchd_pid || true)
    while [ "$tries" -lt 10 ] && { [ -z "$new_pid" ] || [ "$new_pid" = "$pid" ]; }; do
      tries=$((tries + 1))
      sleep 0.1
      new_pid=$(detect_launchd_pid || true)
    done
    if [ -n "$new_pid" ] && pid_alive "$new_pid"; then
      if ! wait_healthy "$new_pid" "$HOST" "$PORT"; then
        die "launchd server pid=$new_pid did not become healthy; see server.log in the state directory"
      fi
    elif [ "$old_alive" = 1 ] || [ "$launchctl_bin" = "/bin/launchctl" ]; then
      if ! wait_healthy "$new_pid" "$HOST" "$PORT"; then
        die "launchd server label=$LABEL did not become healthy; see server.log in the state directory"
      fi
    fi
    if [ -n "$new_pid" ]; then
      echo "restarted under launchd pid=$new_pid"
    else
      echo "restarted under launchd label=$LABEL"
    fi
    return 0
  fi
  cmd_stop
  cmd_start
}

cmd_status() {
  local pid
  if pid=$(verified_pid); then
    echo "running pid=$pid port=$PORT"
  elif pid=$(detect_launchd_pid); then
    echo "running under launchd pid=$pid"
  else
    echo "stopped"
    return 3
  fi
}

# The plist goes to stdout only; nothing is written to any system directory.
cmd_print_plist() {
  python3 -I -B - "$LABEL" "$HOST" "$PORT" "$STATE_DIR" "$SERVER_SCRIPT" "$WORKRO_CONFIG" "$ROUTING_WRITE" \
    "${HOME:-}" <<'PY'
import plistlib
import sys

label, host, port, state_dir, script, config_dir, routing_write, home = sys.argv[1:9]
home = home.rstrip("/")


def portable(path):
    if home and (path == home or path.startswith(home + "/")):
        return "$HOME" + path[len(home):]
    return path


args = ["/usr/bin/env", "python3", "-I", "-B", portable(script), "--host", host, "--port", port]
if config_dir:
    args += ["--workro-config", portable(config_dir)]
if routing_write == "1":
    args.append("--enable-routing-write")
doc = {
    "Label": label,
    "ProgramArguments": args,
    "EnvironmentVariables": {
        "PATH": "$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
                ":$HOME/.config/orca/cli/bin:/usr/sbin:/sbin",
    },
    "RunAtLoad": True,
    "KeepAlive": True,
    "ProcessType": "Background",
    "Umask": 63,
    "WorkingDirectory": portable(state_dir),
    "StandardOutPath": portable(state_dir) + "/server.log",
    "StandardErrorPath": portable(state_dir) + "/server.log",
}
note = (
    "<!--\n"
    "  launchd does not expand $HOME. Before installing, load this file with plistlib, replace every\n"
    "  literal $HOME with the real absolute home path, and write the result to the LaunchAgents folder.\n"
    "  PATH must reach agy, claude, cursor-agent, grok, codex, and orca so that workro doctor finds them.\n"
    "  With a grok-vm lane, also add the non-secret doctor prerequisite paths to EnvironmentVariables:\n"
    "  PROVIDER_CMD, LEGION_CLOUD_LANE_FILE or WORKRO_CLOUD_LANE_FILE, WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX\n"
    "  or WORKRO_INSTABOX_KEY_DIR, and WORKRO_VM_STATE_BASE. During a staged routing check the store still\n"
    "  points WORKRO_CONFIG_DIR at its private stage, so do not set WORKRO_CONFIG_DIR here for that purpose.\n"
    "-->\n"
)
text = plistlib.dumps(doc, sort_keys=False).decode("utf-8")
head, mark, tail = text.partition('<plist version="1.0">\n')
sys.stdout.write(head + mark + note + tail)
PY
}

make_synthetic_config() {
  python3 -I -B - "$EPH_DIR" "$REPO_ROOT/config" <<'PY'
import json
import os
import sys
import time

root, templates = sys.argv[1:3]
cfg, bins = os.path.join(root, "cfg"), os.path.join(root, "bin")
run = os.path.join(cfg, "state", "entry", "run-smoke-1")
for path, mode in ((cfg, 0o700), (bins, 0o700), (os.path.join(run, "engine"), 0o700)):
    os.makedirs(path, mode=mode)
    os.chmod(path, mode)


def write(path, text, mode=0o600):
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(text)
    os.chmod(path, mode)


occupancy = {"ok": True, "now": 0, "hosts": {"host-local": {
    "placements": ["local"], "max_total": 3, "max_heavy": 1, "full": False, "heavy_full": False,
    "engine_seats": [{"node": "node-1", "placement": "local", "kind": "light", "age_s": 5}]}}}
now_ms = int(time.time() * 1000)
items = {
    "id": "smoke-req-1",
    "ok": True,
    "result": {
        "botId": "bot-uid-alpha",
        "botName": "bot-alpha",
        "items": [
            {
                "number": 101, "uid": "item-uid-101", "title": "synthetic item",
                "status": "in_progress", "createdAt": now_ms, "updatedAt": now_ms,
                "links": [{"kind": "pr", "ref": "org/app-alpha#12"}],
            },
            {
                "number": 102, "uid": "item-uid-102", "title": "synthetic question",
                "status": "needs_you", "createdAt": now_ms, "updatedAt": now_ms,
                "links": [],
            },
        ],
        "counts": {"in_progress": 1, "needs_you": 1},
        "nextCursor": None,
    },
    "_meta": {},
}
write(os.path.join(bins, "workro"), "#!/bin/sh\ncase \"$*\" in\n"
      "  *'occupancy show'*) cat <<'JSON'\n" + json.dumps(occupancy) + "\nJSON\n    ;;\n"
      "  doctor*) echo '{\"ok\": true, \"findings\": []}' ;;\n  *) exit 2 ;;\nesac\n", 0o755)
write(os.path.join(bins, "orca"), "#!/bin/sh\ncat <<'JSON'\n" + json.dumps(items) + "\nJSON\n", 0o755)
write(os.path.join(cfg, "live-board.json"), json.dumps({
    "version": 1, "host_label": "host-smoke", "bind_host": "127.0.0.1", "port": 18030,
    "state_dir": os.path.join(root, "board-state"), "launchd_label": "org.example.aro.live-board",
    "workro_bin": os.path.join(bins, "workro"), "orca_cmd": os.path.join(bins, "orca"),
    "local_bots": ["bot-alpha"], "remote_bots": [], "bot_repo_map": {"bot-alpha": "org/app-alpha"},
    "plane_labels": {}, "allowed_hosts": [], "allowed_host_suffixes": [],
    "cache_ttl_s": 2.0, "collection_budget_s": 4.2,
}, indent=2) + "\n")
for name in ("routing.json", "lanes.json", "limits.json"):
    with open(os.path.join(templates, name), encoding="utf-8") as stream:
        write(os.path.join(cfg, name), stream.read())
write(os.path.join(run, "journal.json"), json.dumps({
    "run": "run-smoke-1", "repo": "org/app-alpha", "risk": "normal", "phase": "drive", "status": "running",
    "reason": "", "wave": 1}))
write(os.path.join(run, "engine", "ledger.jsonl"), json.dumps({
    "type": "route", "node": "node-1", "placement": "local", "agent": "codex", "model": "model-x",
    "timestamp": time.time()}) + "\n")
PY
}

# smoke_checks <host> <port> <require-page 0|1> [once-json-file]
smoke_checks() {
  python3 -I -B - "$SERVER_SCRIPT" "$@" <<'PY'
import http.client
import importlib.util
import json
import sys

script, host, port, require_page = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == "1"
spec = importlib.util.spec_from_file_location("live_board_server_smoke", script)
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)

SNAPSHOT_KEYS = {"schema_version", "generated_at", "cached", "cache_age_ms", "read_only", "host", "summary",
                 "planes", "anomalies", "mainline", "routing", "sources"}


def check(condition, label):
    if not condition:
        sys.exit("live-board-ctl: smoke failed: " + label)


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def check_snapshot(doc, label):
    check(set(doc) == SNAPSHOT_KEYS, label + " keys")
    check(doc["schema_version"] == 1 and doc["read_only"] is True, label + " version")
    check(doc["summary"]["anomalies_count"] == len(doc["anomalies"]), label + " anomalies_count")
    check(doc["summary"]["needs_you_total"] == len(doc["mainline"]["needs_you"]), label + " needs_you_total")
    check(all(board.sanitize_text(text, 10 ** 6) == text for text in strings(doc)), label + " leak scan")


def call(method, path, headers=None):
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        body = response.read()
        for name, value in board.SECURITY_HEADERS:
            check(response.getheader(name) == value, "%s %s header %s" % (method, path, name))
        return response, body
    finally:
        conn.close()


if len(sys.argv) > 5:
    with open(sys.argv[5], encoding="utf-8") as stream:
        check_snapshot(json.load(stream), "once-json")

response, body = call("GET", "/")
check(response.status == 200 or (not require_page and response.status == 404), "GET / status")
response, body = call("GET", "/api/health")
health = json.loads(body)
check(response.status == 200 and health["ok"] is True and health["read_only"] is True
      and health["schema_version"] == 1, "GET /api/health")
response, body = call("GET", "/api/snapshot")
check(response.status == 200, "GET /api/snapshot status")
check_snapshot(json.loads(body), "snapshot")
response, body = call("POST", "/api/snapshot")
check(response.status == 405 and response.getheader("Allow") == "GET, HEAD", "POST /api/snapshot")
navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
response, body = call("GET", "/", navigation)
check(response.status == 200 or (not require_page and response.status == 404), "cross-site navigation")
response, body = call("GET", "/api/health", {"Sec-Fetch-Site": "cross-site"})
check(response.status == 403, "cross-site API read")
response, body = call("GET", "/api/routing-config")
if health["routing_config_api"]:
    check(response.status == 200 and len(json.loads(body)["csrf_token"]) == 64, "routing config read")
else:
    check(response.status == 404, "routing config read must be off")
response, body = call("POST", "/api/routing-config/save")
check(response.status == 403, "routing config write gate")
print("smoke ok")
PY
}

cmd_smoke() {
  if [ "$EPHEMERAL" != 1 ]; then
    load_config
    smoke_checks "$HOST" "$PORT" 0
    return 0
  fi
  EPH_DIR=$(mktemp -d "${TMPDIR:-/tmp}/live-board-smoke.XXXXXX")
  EPH_DIR=$(cd "$EPH_DIR" && pwd -P)
  chmod 700 "$EPH_DIR"
  if [ -z "$WORKRO_CONFIG" ]; then
    make_synthetic_config
    WORKRO_CONFIG=$EPH_DIR/cfg
  fi
  local ui_file="$SCRIPT_DIR/index.html"
  if [ ! -f "$ui_file" ]; then
    ui_file="$EPH_DIR/index.html"
    printf '%s\n' '<!doctype html>' '<html lang="en"><head><meta charset="utf-8"><title>live board</title></head>' \
      '<body><p>synthetic smoke page</p></body></html>' >"$ui_file"
  fi
  python3 -I -B "$SERVER_SCRIPT" --workro-config "$WORKRO_CONFIG" --once-json >"$EPH_DIR/once.json" \
    || die "smoke failed: --once-json"
  local port
  port=$(python3 -I -B -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
  local args=(python3 -I -B "$SERVER_SCRIPT" --host 127.0.0.1 --port "$port" --workro-config "$WORKRO_CONFIG"
    --ui-file "$ui_file")
  [ "$ROUTING_WRITE" = 1 ] && args+=(--enable-routing-write)
  "${args[@]}" >"$EPH_DIR/server.log" 2>&1 </dev/null &
  EPH_PID=$!
  wait_healthy "$EPH_PID" 127.0.0.1 "$port" || die "smoke failed: server did not become healthy"
  smoke_checks 127.0.0.1 "$port" 1 "$EPH_DIR/once.json"
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

[ "$#" -ge 1 ] || { usage >&2; exit 64; }
COMMAND=$1
shift
while [ "$#" -gt 0 ]; do
  case "$1" in
    --host|--port|--state-dir|--workro-config)
      [ "$#" -ge 2 ] || die "$1 needs a value"
      case "$1" in
        --host) OPT_HOST=$2 ;;
        --port) OPT_PORT=$2 ;;
        --state-dir) OPT_STATE_DIR=$2 ;;
        --workro-config) WORKRO_CONFIG=$2 ;;
      esac
      shift 2
      ;;
    --enable-routing-write) ROUTING_WRITE=1; shift ;;
    --disable-routing-write) ROUTING_WRITE=0; shift ;;
    --ephemeral) EPHEMERAL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

case "$COMMAND" in
  start) load_config; cmd_start ;;
  stop) load_config; cmd_stop ;;
  restart) load_config; cmd_restart ;;
  status) load_config; cmd_status ;;
  print-plist) load_config; cmd_print_plist ;;
  smoke) cmd_smoke ;;
  -h|--help|help) usage ;;
  *) usage >&2; exit 64 ;;
esac
