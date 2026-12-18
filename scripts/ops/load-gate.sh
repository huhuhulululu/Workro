#!/usr/bin/env bash
# usage: WORKRO_OPS_HOST=<host> WORKRO_OPS_WORKTREE_DIR=<remote-worktree-dir> load-gate.sh <max_1min_load> [writer|gate|other]
#   Required env:
#     WORKRO_OPS_HOST          Remote suite host (no default).
#     WORKRO_OPS_WORKTREE_DIR  Remote parent directory for suite gate worktrees (no default).
#   Refuses (exit 7) when the remote 1-minute load is at or above <max_1min_load>,
#   when mode=writer and a full-suite gate worktree is running on the remote host,
#   or when mode=gate and more than one agy writer is active on the remote host.
#   Mode defaults to writer when <max_1min_load> is 3, else other.
set -u

if [ -z "${WORKRO_OPS_HOST:-}" ]; then
  echo "load-gate: missing required environment variable WORKRO_OPS_HOST" >&2
  exit 2
fi
if [ -z "${WORKRO_OPS_WORKTREE_DIR:-}" ]; then
  echo "load-gate: missing required environment variable WORKRO_OPS_WORKTREE_DIR" >&2
  exit 2
fi
NL=$'\n'
case "$WORKRO_OPS_HOST" in
  -*|*"$NL"*)
    echo "load-gate: invalid WORKRO_OPS_HOST" >&2
    exit 2
    ;;
esac
case "$WORKRO_OPS_WORKTREE_DIR" in
  -*|*"$NL"*)
    echo "load-gate: invalid WORKRO_OPS_WORKTREE_DIR" >&2
    exit 2
    ;;
esac
WT_DIR="$WORKRO_OPS_WORKTREE_DIR"
while [ "${WT_DIR%/}" != "$WT_DIR" ]; do
  WT_DIR="${WT_DIR%/}"
done
if [ -z "$WT_DIR" ]; then
  echo "load-gate: invalid WORKRO_OPS_WORKTREE_DIR" >&2
  exit 2
fi

if [ "$#" -lt 1 ] || [ -z "${1:-}" ]; then
  echo "load-gate: usage: WORKRO_OPS_HOST=<host> WORKRO_OPS_WORKTREE_DIR=<remote-worktree-dir> load-gate.sh <max_1min_load> [writer|gate|other]" >&2
  exit 2
fi
MAX_LOAD="$1"
awk -v m="$MAX_LOAD" 'BEGIN{exit !(m ~ /^[0-9]+(\.[0-9]+)?$/)}' || {
  echo "load-gate: invalid max_1min_load: $MAX_LOAD" >&2
  exit 2
}

if [ "$#" -ge 2 ] && [ -n "${2:-}" ]; then
  M="$2"
elif [ "$MAX_LOAD" = "3" ]; then
  M="writer"
else
  M="other"
fi

Q_WT_DIR=$(printf '%q' "$WT_DIR")
REMOTE_CMD="cut -d\" \" -f1 /proc/loadavg; ls -d -- ${Q_WT_DIR}/wr-p1.* 2>/dev/null | wc -l; ps -eo args | grep -E \"^/usr/bin/python3 -I -B .*/agy-tasks/[^ ]*-impl-\" | grep -v grep | wc -l"
R=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$WORKRO_OPS_HOST" "$REMOTE_CMD" 2>/dev/null) || {
  echo "load-gate: cannot read remote state, refusing"
  exit 7
}

L=$(printf '%s\n' "$R" | sed -n 1p | tr -d '[:space:]')
G=$(printf '%s\n' "$R" | sed -n 2p | tr -d '[:space:]')
W=$(printf '%s\n' "$R" | sed -n 3p | tr -d '[:space:]')

[ -n "$L" ] && [ -n "$G" ] && [ -n "$W" ] || {
  echo "load-gate: incomplete remote state, refusing"
  exit 7
}
awk -v l="$L" 'BEGIN{exit !(l ~ /^[0-9]+(\.[0-9]+)?$/)}' || {
  echo "load-gate: invalid remote load $L, refusing"
  exit 7
}
case "$G" in ''|*[!0-9]*) echo "load-gate: invalid remote gate count, refusing"; exit 7 ;; esac
case "$W" in ''|*[!0-9]*) echo "load-gate: invalid remote writer count, refusing"; exit 7 ;; esac

awk -v l="$L" -v m="$MAX_LOAD" 'BEGIN{exit !(l+0 < m+0)}' || {
  echo "load-gate: remote 1-min load $L >= $MAX_LOAD, refusing"
  exit 7
}
[ "$M" = writer ] && [ "$G" -gt 0 ] && {
  echo "load-gate: full-suite gate running on remote ($G), writer refused"
  exit 7
}
[ "$M" = gate ] && [ "$W" -gt 1 ] && {
  echo "load-gate: $W agy writers active on remote, gate refused"
  exit 7
}

echo "load-gate: mode=$M load $L < $MAX_LOAD, gates=$G writers=$W, ok"
