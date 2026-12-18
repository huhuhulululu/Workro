#!/usr/bin/env bash
# usage: WORKRO_OPS_PREMISE=<premise-file> WORKRO_OPS_SPEC=<spec-file> source scripts/ops/launch-guard.sh
#   Required env: WORKRO_OPS_PREMISE, WORKRO_OPS_SPEC (no defaults).
#   Meant to be sourced by launch scripts (also runnable directly).
#   Refuses (non-zero, one line to stderr) unless WORKRO_OPS_PREMISE exists,
#   is non-empty, and has a newer modification time than WORKRO_OPS_SPEC.
#   After starting the background runner, call scripts/ops/launch-wait.sh to wait
#   for the first route row or surface a preflight refusal in the launch call:
#     scripts/ops/launch-wait.sh <state-dir> <runner-pid> <log-file> [wait-seconds]

_workro_launch_guard() {
  local premise="${WORKRO_OPS_PREMISE:-}"
  local spec="${WORKRO_OPS_SPEC:-}"
  if [ -z "$premise" ]; then
    echo "launch-guard: missing required environment variable WORKRO_OPS_PREMISE" >&2
    return 2
  fi
  if [ -z "$spec" ]; then
    echo "launch-guard: missing required environment variable WORKRO_OPS_SPEC" >&2
    return 2
  fi
  if [ ! -f "$spec" ]; then
    echo "launch-guard: spec file missing: $spec" >&2
    return 1
  fi
  if [ ! -f "$premise" ]; then
    echo "launch-guard: premise file missing: $premise" >&2
    return 1
  fi
  if [ ! -s "$premise" ]; then
    echo "launch-guard: premise file empty: $premise" >&2
    return 1
  fi
  if ! python3 -I -B - "$premise" "$spec" <<'PY'
import os
import sys

try:
    p_mtime = os.stat(sys.argv[1]).st_mtime_ns
    s_mtime = os.stat(sys.argv[2]).st_mtime_ns
except OSError:
    sys.exit(1)
sys.exit(0 if p_mtime > s_mtime else 1)
PY
  then
    echo "launch-guard: premise file is not newer than spec: $premise" >&2
    return 1
  fi
  return 0
}

_workro_launch_guard_rc=0
_workro_launch_guard || _workro_launch_guard_rc=$?
unset -f _workro_launch_guard
if [ "${BASH_SOURCE[0]:-}" != "$0" ]; then
  return "$_workro_launch_guard_rc"
fi
exit "$_workro_launch_guard_rc"
