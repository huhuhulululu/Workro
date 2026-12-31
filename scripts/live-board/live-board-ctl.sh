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
LOCK_STALE_SECONDS=60
POLL_S=0.2
FAST_POLL_S=0.1
WAIT_TRIES=50
SHORT_WAIT_TRIES=25
SETTLE_TRIES=20
EPH_DIR=""
EPH_PID=""

init_timing_overrides() {
  local raw clamped
  raw=${LIVE_BOARD_CTL_POLL_S:-}
  if [ -n "$raw" ] && [[ "$raw" =~ ^([0-9]+(\.[0-9]+)?|\.[0-9]+)$ ]]; then
    clamped=$(LC_ALL=C awk -v v="$raw" 'BEGIN {
      if (v + 0 <= 0) { exit 1 }
      if (v < 0.01) v = 0.01
      if (v > 1.0) v = 1.0
      printf "%.4f\n", v
    }' 2>/dev/null || true)
    if [ -n "$clamped" ]; then
      POLL_S=$clamped
      FAST_POLL_S=$clamped
    fi
  fi

  raw=${LIVE_BOARD_CTL_WAIT_TRIES:-}
  case "$raw" in
    ''|*[!0-9]*) ;;
    *)
      raw=${raw#"${raw%%[!0]*}"}
      if [ -n "$raw" ]; then
        if [ "${#raw}" -gt 9 ]; then
          clamped=200
        else
          clamped=$raw
          if [ "$clamped" -lt 2 ]; then clamped=2; fi
          if [ "$clamped" -gt 200 ]; then clamped=200; fi
        fi
        WAIT_TRIES=$clamped
        SHORT_WAIT_TRIES=$((WAIT_TRIES / 2))
        if [ "$SHORT_WAIT_TRIES" -lt 2 ]; then SHORT_WAIT_TRIES=2; fi
        SETTLE_TRIES=$((WAIT_TRIES * 2 / 5))
        if [ "$SETTLE_TRIES" -lt 2 ]; then SETTLE_TRIES=2; fi
        if [ "$SETTLE_TRIES" -gt 20 ]; then SETTLE_TRIES=20; fi
      fi
      ;;
  esac
}
init_timing_overrides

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
    sys.exit(0 if response.status == 200 and json.load(response).get("ok") is True else 1)
PY
}

stop_listener_alive() {
  python3 -I -B - "$1" "$2" <<'PY' >/dev/null 2>&1
import http.client, sys
conn = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2]), timeout=2)
try:
    conn.request("GET", "/api/health")
    response = conn.getresponse()
    status = response.status
    try:
        response.read(1024)
    except Exception:
        pass
except Exception:
    sys.exit(1)
finally:
    conn.close()
sys.exit(0 if 100 <= status <= 599 else 1)
PY
}

wait_healthy() {
  local pid=$1 host=$2 port=$3 tries=0
  while [ "$tries" -lt "$WAIT_TRIES" ]; do
    if [ -n "$pid" ]; then
      pid_alive "$pid" || return 1
    fi
    if healthy "$host" "$port"; then return 0; fi
    tries=$((tries + 1))
    sleep "$POLL_S"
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

# Return 0 if $1 is a live non-zombie process, 1 if invalid, dead, or zombie.
# Returning 0 (treating the PID as alive) when kill -0 succeeds but `ps` fails
# is intentional fail-closed retention so callers never steal ctl.lock, drop
# server.pid, or report a still-running job as stopped.
pid_alive() {
  local pid=$1 stat_out
  case "$pid" in
    ''|0*|*[!0-9]*) return 1 ;;
  esac
  kill -0 "$pid" 2>/dev/null || return 1
  if ! stat_out=$(ps -o stat= -p "$pid" 2>/dev/null); then
    # Process responded to kill -0; intentionally return 0 (treat as alive) so
    # callers fail closed and never steal ctl.lock or drop server.pid.
    return 0
  fi
  stat_out=$(printf '%s\n' "$stat_out" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e '/^$/d')
  case "$stat_out" in
    Z) return 1 ;;
    Z*[!A-Za-z0-9+\<\>]*) return 0 ;;
    Z*) return 1 ;;
  esac
  return 0
}

# Inspect $1 (ctl.lock) while holding exclusive flock on $STATE_DIR.
# Exit codes:
#   0 -> stale empty dir or stale 0-byte pid file (age >= $2 seconds); safe to remove
#   2 -> valid regular pid file owned by us; prints integer PID on stdout
#   1 -> live, fresh, or unexpected lock; caller must refuse
inspect_ctl_lock() {
  python3 -I -B - "$1" "$2" <<'PY' 2>/dev/null
import os, re, stat, sys, time

lock_dir = sys.argv[1]
stale_s = float(sys.argv[2])
uid = os.getuid()
now = time.time()

try:
    lst = os.lstat(lock_dir)
except OSError:
    sys.exit(1)

if not stat.S_ISDIR(lst.st_mode) or lst.st_uid != uid:
    sys.exit(1)

try:
    entries = os.listdir(lock_dir)
except OSError:
    sys.exit(1)

if entries == []:
    if (now - lst.st_mtime) >= stale_s:
        sys.exit(0)
    sys.exit(1)

if entries != ["pid"]:
    sys.exit(1)

pid_path = os.path.join(lock_dir, "pid")
try:
    pst = os.lstat(pid_path)
except OSError:
    sys.exit(1)

if not stat.S_ISREG(pst.st_mode) or pst.st_uid != uid:
    sys.exit(1)

if pst.st_size == 0:
    if (now - max(lst.st_mtime, pst.st_mtime)) >= stale_s:
        sys.exit(0)
    sys.exit(1)

if pst.st_size > 32:
    sys.exit(1)

flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
try:
    fd = os.open(pid_path, flags)
    try:
        raw = os.read(fd, 32).decode("ascii", errors="strict").strip()
    finally:
        os.close(fd)
except (OSError, UnicodeDecodeError):
    sys.exit(1)

if raw == "":
    if (now - max(lst.st_mtime, pst.st_mtime)) >= stale_s:
        sys.exit(0)
    sys.exit(1)

if not re.fullmatch(r"[1-9][0-9]*", raw):
    sys.exit(1)

print(raw)
sys.exit(2)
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
  local lock=$STATE_DIR/ctl.lock tries=0 owner rc
  while ! mkdir -m 700 "$lock" 2>/dev/null; do
    owner=""
    rc=0
    owner=$(inspect_ctl_lock "$lock" "$LOCK_STALE_SECONDS") || rc=$?
    if [ "$rc" -eq 0 ]; then
      # Verified stale empty/0-byte lock under exclusive flock on $STATE_DIR.
      rm -rf "$lock"
      continue
    elif [ "$rc" -eq 2 ] && [ -n "$owner" ]; then
      # A holder that no longer exists left the lock behind; fail closed if ps fails.
      if ! pid_alive "$owner"; then
        rm -rf "$lock"
        continue
      fi
    fi
    tries=$((tries + 1))
    [ "$tries" -gt "$WAIT_TRIES" ] && die "another live-board-ctl holds the lock"
    sleep "$POLL_S"
  done
  LOCK_HELD=1
  echo "$$" >"$lock/pid"
  chmod 600 "$lock/pid"
}

pid_lstart() {
  local out
  out=$(ps -ww -o lstart= -p "$1" 2>/dev/null) || return $?
  printf '%s\n' "$out" | tr -s ' ' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

pid_command() {
  local out
  out=$(ps -ww -o command= -p "$1" 2>/dev/null) || return $?
  printf '%s\n' "$out" | tr -s ' ' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

# Exit codes:
#   0 -> argv read succeeded and matches live_board_server.py with --port "$2"
#   2 -> argv read succeeded and executable script is NOT live_board_server.py
#   3 -> argv read succeeded and executable script IS live_board_server.py, but --port differs/missing
#   1 -> argv could not be read or arguments invalid
pid_matches_live_board_argv() {
  local pid=$1 port=$2
  case "$pid" in ''|0*|*[!0-9]*) return 1 ;; esac
  case "$port" in ''|0*|*[!0-9]*) return 1 ;; esac
  # ps flattens argv, so a space inside a filename cannot be distinguished from a separator.
  python3 -I -B - "$pid" "$port" <<'PY' 2>/dev/null
import os, sys

pid, port = map(int, sys.argv[1:])
if not (0 < pid < 2**31 and 0 < port <= 65535):
    sys.exit(1)
try:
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
            raw = stream.read()
        if not raw:
            sys.exit(1)
        argv = raw.split(b"\0")
    else:
        sys.exit(1)
except Exception:
    sys.exit(1)

args = argv[1:]
while args and args[0] in (b"-I", b"-B"):
    args.pop(0)
if not args or os.path.basename(args[0]) != b"live_board_server.py":
    sys.exit(2)
if args.count(b"--port") != 1:
    sys.exit(3)
i = args.index(b"--port") + 1
if i >= len(args) or args[i] != str(port).encode():
    sys.exit(3)
sys.exit(0)
PY
}

# Print the recorded pid only when it is still our server: same script, same port, same start time.
verified_pid() {
  local pid port lstart observed_lstart
  [ -f "$PID_FILE" ] || return 1
  { IFS= read -r pid; IFS= read -r port; IFS= read -r lstart; } <"$PID_FILE" || return 1
  pid_matches_live_board_argv "$pid" "$port" || return 1
  observed_lstart=$(pid_lstart "$pid") || return 1
  [ -n "$lstart" ] && [ "$observed_lstart" = "$lstart" ] || return 1
  echo "$pid"
}

# Inspect $PID_FILE when it exists.
# Exit codes:
#   0 -> verified as our live-board server; prints PID on stdout
#   2 -> confirmed stale, dead, or genuinely unrelated process; safe to remove $PID_FILE
#   1 -> process is alive and identity is indeterminate (e.g. ps failed/empty or corrupt/mismatched port);
#        prints raw PID, keep $PID_FILE
inspect_pid_file() {
  local pid="" raw_pid="" raw_port="" stored_lstart=""
  local observed_lstart="" observed_cmd="" lstart_rc=0 cmd_rc=0 argv_rc=0
  [ -f "$PID_FILE" ] || return 2
  if pid=$(verified_pid); then
    echo "$pid"
    return 0
  fi
  { IFS= read -r raw_pid; IFS= read -r raw_port; IFS= read -r stored_lstart; } <"$PID_FILE" || true
  case "$raw_pid" in
    ''|0*|*[!0-9]*) return 2 ;;
  esac
  if ! kill -0 "$raw_pid" 2>/dev/null || ! pid_alive "$raw_pid"; then
    return 2
  fi
  # Process is alive: re-check identity cleanly before ever removing server.pid.
  if pid=$(verified_pid); then
    echo "$pid"
    return 0
  fi
  observed_lstart=$(pid_lstart "$raw_pid") || lstart_rc=$?
  observed_cmd=$(pid_command "$raw_pid") || cmd_rc=$?
  if [ "$lstart_rc" -ne 0 ] || [ -z "$observed_lstart" ] || [ "$cmd_rc" -ne 0 ] || [ -z "$observed_cmd" ]; then
    echo "$raw_pid"
    return 1
  fi
  argv_rc=0
  pid_matches_live_board_argv "$raw_pid" "$raw_port" || argv_rc=$?
  if [ "$argv_rc" -eq 0 ] && [ -n "$stored_lstart" ] && [ "$observed_lstart" = "$stored_lstart" ]; then
    echo "$raw_pid"
    return 0
  fi
  if [ -n "$stored_lstart" ] && [ "$observed_lstart" != "$stored_lstart" ]; then
    return 2
  fi
  # A live live_board_server.py whose server.pid has a corrupt/mismatched port
  # line (argv_rc=3) must fail closed as indeterminate (rc=1) rather than being
  # treated as unrelated (rc=2), while unrelated scripts with similar substrings
  # (argv_rc=2) remain safe to clear.
  if [ "$argv_rc" -eq 3 ]; then
    case "$observed_cmd" in
      *live_board_server.py*)
        echo "$raw_pid"
        return 1
        ;;
    esac
    echo "$raw_pid"
    return 1
  fi
  if [ "$argv_rc" -eq 2 ]; then
    return 2
  fi
  case "$observed_cmd" in
    *live_board_server.py*)
      echo "$raw_pid"
      return 1
      ;;
    *)
      return 2
      ;;
  esac
}

terminate_verified_pid() {
  local target_pid=$1 tries=0
  if pid_alive "$target_pid" && [ "$(verified_pid || true)" = "$target_pid" ]; then
    kill -TERM "$target_pid" 2>/dev/null || true
    tries=0
    while pid_alive "$target_pid" && [ "$tries" -lt "$WAIT_TRIES" ]; do
      tries=$((tries + 1))
      sleep "$POLL_S"
    done
  fi
  if pid_alive "$target_pid" && [ "$(verified_pid || true)" = "$target_pid" ]; then
    kill -KILL "$target_pid" 2>/dev/null || true
    tries=0
    while pid_alive "$target_pid" && [ "$tries" -lt "$SHORT_WAIT_TRIES" ]; do
      tries=$((tries + 1))
      sleep "$FAST_POLL_S"
    done
  fi
  if pid_alive "$target_pid"; then
    die "server pid=$target_pid did not exit after SIGKILL"
  fi
}

launchd_list_output() {
  command -v launchctl >/dev/null 2>&1 || return 1
  launchctl list "$LABEL" 9<&- 2>/dev/null
}

launchd_loaded() {
  launchd_list_output >/dev/null
}

parse_launchd_pid() {
  printf '%s\n' "$1" | awk '!found && /^[[:space:]]*"PID" = [1-9][0-9]*;$/ { sub(/^[[:space:]]*"PID" = /, ""); sub(/;$/, ""); print; found = 1 }'
}

detect_launchd_pid() {
  local out pid
  out=$(launchd_list_output) || return 1
  pid=$(parse_launchd_pid "$out")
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
  local file_pid="" pid_rc=0 pid_mismatch=0
  local launchd_out="" launchd_pid="" launchd_was_loaded=0 uid target tries=0
  ensure_state_dir
  acquire_lock
  if launchd_out=$(launchd_list_output); then
    launchd_was_loaded=1
    launchd_pid=$(parse_launchd_pid "$launchd_out")
  fi

  # Boot out launchd first even when server.pid verifies so KeepAlive cannot respawn.
  if [ "$launchd_was_loaded" = 1 ]; then
    uid=$(id -u)
    target="gui/${uid}/${LABEL}"
    launchctl bootout "$target" 9<&- || die "launchctl bootout failed for ${target}"
    tries=0
    while launchd_loaded && [ "$tries" -lt "$WAIT_TRIES" ]; do
      tries=$((tries + 1))
      sleep "$POLL_S"
    done
    if launchd_loaded; then
      die "launchd job ${LABEL} is still loaded after bootout"
    fi
  fi

  if [ -f "$PID_FILE" ]; then
    pid_rc=0
    file_pid=$(inspect_pid_file) || pid_rc=$?
    if [ "$pid_rc" -eq 0 ] && [ -n "$file_pid" ]; then
      terminate_verified_pid "$file_pid"
      rm -f "$PID_FILE"
    elif [ "$pid_rc" -eq 2 ]; then
      rm -f "$PID_FILE"
      pid_mismatch=1
      file_pid=""
    else
      die "live pid=${file_pid:-unknown} in server.pid could not be verified (ps failed or server.pid metadata did not match)"
    fi
  fi

  if [ "$launchd_was_loaded" = 1 ]; then
    if [ -n "$launchd_pid" ]; then
      tries=0
      while pid_alive "$launchd_pid" && [ "$tries" -lt "$WAIT_TRIES" ]; do
        tries=$((tries + 1))
        sleep "$POLL_S"
      done
      if pid_alive "$launchd_pid"; then
        die "launchd job pid=$launchd_pid is still alive after bootout"
      fi
    fi
    tries=0
    while stop_listener_alive "$HOST" "$PORT" && [ "$tries" -lt "$SHORT_WAIT_TRIES" ]; do
      tries=$((tries + 1))
      sleep "$POLL_S"
    done
    if stop_listener_alive "$HOST" "$PORT"; then
      die "live board is still responding on /api/health after launchctl bootout"
    fi
    echo "stopped"
    return 0
  fi

  if [ -n "$file_pid" ]; then
    tries=0
    while stop_listener_alive "$HOST" "$PORT" && [ "$tries" -lt "$SHORT_WAIT_TRIES" ]; do
      tries=$((tries + 1))
      sleep "$POLL_S"
    done
    if stop_listener_alive "$HOST" "$PORT"; then
      die "live board is still responding on /api/health after stop"
    fi
    echo "stopped"
    return 0
  fi

  if stop_listener_alive "$HOST" "$PORT"; then
    die "live board is still responding on /api/health; cannot confirm stopped"
  fi
  if [ "$pid_mismatch" = 1 ]; then
    echo "pid file did not match a running live-board server; no signal sent"
    return 0
  fi
  echo "not running"
}

cmd_restart() {
  local launchd_out="" pid="" uid target new_pid="" tries=0
  local detached_pid="" pid_rc=0
  ensure_state_dir
  acquire_lock
  if launchd_out=$(launchd_list_output); then
    pid=$(parse_launchd_pid "$launchd_out")
    if [ -f "$PID_FILE" ]; then
      pid_rc=0
      detached_pid=$(inspect_pid_file) || pid_rc=$?
      if [ "$pid_rc" -eq 0 ] && [ -n "$detached_pid" ]; then
        if [ -z "$pid" ] || [ "$detached_pid" != "$pid" ]; then
          terminate_verified_pid "$detached_pid"
          rm -f "$PID_FILE"
        fi
      elif [ "$pid_rc" -eq 2 ]; then
        rm -f "$PID_FILE"
      else
        die "live pid=${detached_pid:-unknown} in server.pid could not be verified (ps failed or server.pid metadata did not match)"
      fi
    fi
    uid=$(id -u)
    target="gui/${uid}/${LABEL}"
    launchctl kickstart -k "$target" 9<&- || die "launchctl kickstart -k failed for ${target}"
    rm -f "$PID_FILE"
    new_pid=$(detect_launchd_pid || true)
    while [ "$tries" -lt "$SETTLE_TRIES" ] && { [ -z "$new_pid" ] || { [ -n "$pid" ] && [ "$new_pid" = "$pid" ]; }; }; do
      tries=$((tries + 1))
      sleep "$FAST_POLL_S"
      new_pid=$(detect_launchd_pid || true)
    done
    if [ -n "$pid" ] && [ "$new_pid" = "$pid" ]; then
      new_pid=""
    fi
    if ! wait_healthy "$new_pid" "$HOST" "$PORT"; then
      die "restarted launchd job did not become healthy; see server.log in the state directory"
    fi
    if [ -z "$new_pid" ]; then
      new_pid=$(detect_launchd_pid || true)
      if [ -n "$pid" ] && [ "$new_pid" = "$pid" ]; then
        new_pid=""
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
