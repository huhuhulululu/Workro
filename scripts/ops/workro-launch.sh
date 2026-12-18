#!/usr/bin/env bash
# usage:
#   DEST_ROOT=/abs/deploy [SRC_ROOT=/abs/repo] workro-launch.sh [launch] [--dest-root PATH] [--src-root PATH] [--deploy-lock-timeout SEC] [--] <workro-run args...>
#   DEST_ROOT=/abs/deploy workro-launch.sh cleanup [--dest-root PATH] [--json]
set -u

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)" || {
  echo "workro-launch: refused (helper_missing): cannot resolve script directory" >&2
  exit 2
}
HELPER="${SCRIPT_DIR}/workro_launch.py"
if [ -L "$HELPER" ] || [ ! -f "$HELPER" ] || [ ! -r "$HELPER" ]; then
  echo "workro-launch: refused (helper_missing): missing or invalid ${HELPER}" >&2
  exit 2
fi
exec python3 -I -B "$HELPER" "$@"
