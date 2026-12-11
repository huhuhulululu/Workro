#!/usr/bin/env bash
# scripts/probe-local.sh — Lightweight no-op probe for the local Orca lane.
# Verifies local Orca runtime readiness, orchestration worker-list API, and a
# no-op terminal create/wait/close lifecycle without dispatching any real work.
# Writes scrubbed pass/fail + timing report to docs/probes/local-<date>.md.

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
ORCA_BIN="${ORCA_CLI_COMMAND:-orca}"
PROBE_DATE="$(date -u +%Y-%m-%d)"
OUT_PATH=""
WAIT_TIMEOUT_MS="${WORKRO_PROBE_TIMEOUT_MS:-15000}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --date)
      [ "$#" -ge 2 ] || { printf 'probe-local: --date requires a value\n' >&2; exit 2; }
      PROBE_DATE="$2"
      shift 2
      ;;
    --output)
      [ "$#" -ge 2 ] || { printf 'probe-local: --output requires a value\n' >&2; exit 2; }
      OUT_PATH="$2"
      shift 2
      ;;
    -h|--help)
      printf 'Usage: %s [--date YYYY-MM-DD] [--output path]\n' "$0"
      exit 0
      ;;
    *)
      printf 'probe-local: unknown argument: %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

if [ -z "$OUT_PATH" ]; then
  OUT_PATH="${REPO_ROOT}/docs/probes/local-${PROBE_DATE}.md"
fi

now_ms() {
  python3 -I -B -c 'import time; print(int(time.time() * 1000))'
}

parse_json_field() {
  python3 -I -B -c '
import json, sys
mode = sys.argv[1]
raw = sys.stdin.read()
try:
    doc = json.loads(raw)
except Exception:
    sys.exit(1)
if not isinstance(doc, dict) or doc.get("ok") is not True:
    sys.exit(1)
res = doc.get("result")
if not isinstance(res, dict):
    sys.exit(1)
if mode == "status":
    graph = res.get("graph") if isinstance(res.get("graph"), dict) else {}
    app = res.get("app") if isinstance(res.get("app"), dict) else {}
    if graph.get("state") == "ready" or app.get("running") is True:
        print("ready")
        sys.exit(0)
    sys.exit(1)
elif mode == "workers":
    if isinstance(res.get("workers"), list):
        print(len(res["workers"]))
        sys.exit(0)
    sys.exit(1)
elif mode == "term_id":
    term = res.get("terminal")
    tid = None
    if isinstance(term, dict):
        tid = term.get("id") or term.get("handle") or term.get("terminalId")
    elif isinstance(term, str) and term.strip():
        tid = term.strip()
    if not tid:
        tid = res.get("terminalId") or res.get("id") or res.get("handle")
    if isinstance(tid, str) and tid.strip():
        print(tid.strip())
        sys.exit(0)
    sys.exit(1)
elif mode == "wait":
    wait_obj = res.get("wait") if isinstance(res.get("wait"), dict) else res
    if wait_obj.get("satisfied") is False:
        sys.exit(1)
    code = wait_obj.get("exitCode")
    if code is None or code == 0:
        print("0" if code == 0 else "ok")
        sys.exit(0)
    sys.exit(1)
sys.exit(1)
' "$1"
}

TERM_ID=""
CLOSED=0
cleanup() {
  if [ -n "$TERM_ID" ] && [ "$CLOSED" -eq 0 ]; then
    "$ORCA_BIN" terminal close --environment local --terminal "$TERM_ID" --json >/dev/null 2>&1 || true
    CLOSED=1
  fi
}
trap cleanup EXIT INT TERM

STARTED_AT_UTC="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
TOTAL_T0="$(now_ms)"
OVERALL="PASS"

# Step 1: Orca local runtime status
S1_T0="$(now_ms)"
S1_STATUS="FAIL"
S1_DETAIL="status command failed"
if S1_OUT="$("$ORCA_BIN" status --environment local --json 2>/dev/null)"; then
  if printf '%s' "$S1_OUT" | parse_json_field status >/dev/null 2>&1; then
    S1_STATUS="PASS"
    S1_DETAIL="local runtime ready"
  else
    S1_DETAIL="local runtime not ready"
    OVERALL="FAIL"
  fi
else
  OVERALL="FAIL"
fi
S1_MS="$(( $(now_ms) - S1_T0 ))"

# Step 2: Orca local orchestration worker-list API (read-only)
S2_T0="$(now_ms)"
S2_STATUS="FAIL"
S2_DETAIL="worker-list command failed"
if S2_OUT="$("$ORCA_BIN" orchestration worker-list --environment local --terminal-state active --limit 1 --json 2>/dev/null)"; then
  if printf '%s' "$S2_OUT" | parse_json_field workers >/dev/null 2>&1; then
    S2_STATUS="PASS"
    S2_DETAIL="orchestration API ok"
  else
    S2_DETAIL="invalid worker-list JSON"
    OVERALL="FAIL"
  fi
else
  OVERALL="FAIL"
fi
S2_MS="$(( $(now_ms) - S2_T0 ))"

# Step 3: No-op local terminal create -> wait -> close (no agent / no real work)
S3_T0="$(now_ms)"
S3_STATUS="FAIL"
S3_DETAIL="skipped (runtime not ready)"
if [ "$S1_STATUS" = "PASS" ]; then
  if C_OUT="$("$ORCA_BIN" terminal create --environment local --worktree current --title "workro-probe" --command "printf 'WORKRO_PROBE_OK\n'; exit 0" --json 2>/dev/null)"; then
    if TERM_ID="$(printf '%s' "$C_OUT" | parse_json_field term_id 2>/dev/null)" && [ -n "$TERM_ID" ]; then
      if W_OUT="$("$ORCA_BIN" terminal wait --environment local --terminal "$TERM_ID" --for exit --timeout-ms "$WAIT_TIMEOUT_MS" --json 2>/dev/null)" \
        && printf '%s' "$W_OUT" | parse_json_field wait >/dev/null 2>&1; then
        if "$ORCA_BIN" terminal close --environment local --terminal "$TERM_ID" --json >/dev/null 2>&1; then
          CLOSED=1
          S3_STATUS="PASS"
          S3_DETAIL="create -> wait(exit=0) -> close ok"
        else
          S3_DETAIL="terminal close failed"
          OVERALL="FAIL"
        fi
      else
        S3_DETAIL="terminal wait failed or non-zero exit"
        OVERALL="FAIL"
        "$ORCA_BIN" terminal close --environment local --terminal "$TERM_ID" --json >/dev/null 2>&1 || true
        CLOSED=1
      fi
    else
      S3_DETAIL="terminal create returned no handle"
      OVERALL="FAIL"
    fi
  else
    S3_DETAIL="terminal create failed"
    OVERALL="FAIL"
  fi
fi
S3_MS="$(( $(now_ms) - S3_T0 ))"

TOTAL_MS="$(( $(now_ms) - TOTAL_T0 ))"

mkdir -p "$(dirname "$OUT_PATH")"
{
  printf '# Local Orca Lane Probe (%s)\n\n' "$PROBE_DATE"
  printf -- '- **Result**: `%s`\n' "$OVERALL"
  printf -- '- **Probed At (UTC)**: `%s`\n' "$STARTED_AT_UTC"
  printf -- '- **Total Timing**: `%s ms`\n' "$TOTAL_MS"
  printf -- '- **Mode**: No-op local runtime + orchestration API + shell terminal create/wait/close (zero agent dispatch, no real work)\n\n'
  printf '| Step | Result | Timing | Detail |\n'
  printf '|---|---|---|---|\n'
  printf '| `runtime_status` | %s | %s ms | %s |\n' "$S1_STATUS" "$S1_MS" "$S1_DETAIL"
  printf '| `orchestration_list` | %s | %s ms | %s |\n' "$S2_STATUS" "$S2_MS" "$S2_DETAIL"
  printf '| `terminal_noop_lifecycle` | %s | %s ms | %s |\n' "$S3_STATUS" "$S3_MS" "$S3_DETAIL"
} > "$OUT_PATH"

printf 'probe-local: %s (%s ms) -> %s\n' "$OVERALL" "$TOTAL_MS" "$OUT_PATH"
[ "$OVERALL" = "PASS" ]
