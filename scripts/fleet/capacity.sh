#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)" || {
  echo "ERROR: failed to resolve script directory" >&2
  exit 2
}
if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found on PATH" >&2
  exit 2
fi
if [ "$#" -gt 0 ]; then
  exec python3 -I -B "${SCRIPT_DIR}/capacity.py" "$@"
else
  exec python3 -I -B "${SCRIPT_DIR}/capacity.py"
fi
