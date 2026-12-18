#!/usr/bin/env bash
# usage: WORKRO_OPS_HOST=<host> WORKRO_OPS_DIR=<ops-dir> WORKRO_OPS_REMOTE_REPO=<remote-repo> WORKRO_OPS_WORKTREE_DIR=<remote-worktree-dir> suite2.sh <out> <base> [head...]
#   Required env:
#     WORKRO_OPS_HOST          Remote suite host (no default).
#     WORKRO_OPS_DIR           Local directory containing load-gate.sh (no default).
#     WORKRO_OPS_REMOTE_REPO   Repository checkout path on the remote host (no default).
#     WORKRO_OPS_WORKTREE_DIR  Remote parent directory for temporary suite worktrees (no default).
#   Optional env:
#     WORKRO_SUITE_JOBS       Parallel pytest worker count (positive int, default 2).
#   Merges <head...> onto <base> in a detached worktree on the remote host, runs the full
#   suite and leak scan, and writes the gate record lines to <out> in fixed order:
#   tree SHA, suite_jobs, pytest passed lines, leak=<rc>, suite_seconds=<sec>.
#   The remote repo path is resolved to an absolute path before any cd, and cleanup removes
#   both the temporary worktree directory and its git worktree registration.
set -u

if [ -z "${WORKRO_OPS_HOST:-}" ]; then
  echo "suite2: missing required environment variable WORKRO_OPS_HOST" >&2
  exit 2
fi
if [ -z "${WORKRO_OPS_DIR:-}" ]; then
  echo "suite2: missing required environment variable WORKRO_OPS_DIR" >&2
  exit 2
fi
if [ -z "${WORKRO_OPS_REMOTE_REPO:-}" ]; then
  echo "suite2: missing required environment variable WORKRO_OPS_REMOTE_REPO" >&2
  exit 2
fi
if [ -z "${WORKRO_OPS_WORKTREE_DIR:-}" ]; then
  echo "suite2: missing required environment variable WORKRO_OPS_WORKTREE_DIR" >&2
  exit 2
fi
NL=$'\n'
case "$WORKRO_OPS_HOST" in
  -*|*"$NL"*)
    echo "suite2: invalid WORKRO_OPS_HOST" >&2
    exit 2
    ;;
esac
case "$WORKRO_OPS_REMOTE_REPO" in
  *"$NL"*)
    echo "suite2: invalid WORKRO_OPS_REMOTE_REPO" >&2
    exit 2
    ;;
esac
case "$WORKRO_OPS_WORKTREE_DIR" in
  -*|*"$NL"*)
    echo "suite2: invalid WORKRO_OPS_WORKTREE_DIR" >&2
    exit 2
    ;;
esac
WT_DIR="$WORKRO_OPS_WORKTREE_DIR"
while [ "${WT_DIR%/}" != "$WT_DIR" ]; do
  WT_DIR="${WT_DIR%/}"
done
if [ -z "$WT_DIR" ]; then
  echo "suite2: invalid WORKRO_OPS_WORKTREE_DIR" >&2
  exit 2
fi

if [ "$#" -lt 2 ] || [ -z "${1:-}" ] || [ -z "${2:-}" ]; then
  echo "suite2: usage: WORKRO_OPS_HOST=<host> WORKRO_OPS_DIR=<ops-dir> WORKRO_OPS_REMOTE_REPO=<remote-repo> WORKRO_OPS_WORKTREE_DIR=<remote-worktree-dir> suite2.sh <out> <base> [head...]" >&2
  exit 2
fi

JOBS="${WORKRO_SUITE_JOBS:-2}"
case "$JOBS" in
  ''|0*|*[!0-9]*)
    echo "suite2: invalid WORKRO_SUITE_JOBS: $JOBS" >&2
    exit 2
    ;;
esac

OUT="$1"
B="$2"
shift 2

bash "$WORKRO_OPS_DIR/load-gate.sh" 4 gate > "$OUT.gatecheck" 2>&1 || {
  cat "$OUT.gatecheck" > "$OUT"
  echo SUITE_DONE
  exit 3
}

Q_REMOTE_REPO=$(printf '%q' "$WORKRO_OPS_REMOTE_REPO")
Q_WORKTREE_DIR=$(printf '%q' "$WT_DIR")
Q_BASE=$(printf '%q' "$B")
Q_JOBS=$(printf '%q' "$JOBS")
Q_HEADS=""
for _h in "$@"; do
  Q_HEADS="${Q_HEADS} $(printf '%q' "$_h")"
done

ssh "$WORKRO_OPS_HOST" "bash -s" > "$OUT" 2>&1 <<EOF
R=\$(cd -- ${Q_REMOTE_REPO} && pwd -P) || exit 1
cd "\$R" && git fetch -q origin main 'refs/heads/workro/*:refs/remotes/origin/workro/*' || exit 1
mkdir -p ${Q_WORKTREE_DIR} || exit 1
T=\$(mktemp -d ${Q_WORKTREE_DIR}/wr-p1.XXXX) || exit 1
T=\$(cd "\$T" && pwd -P) || exit 1
trap 'cd /; git -C "\$R" worktree remove --force "\$T" 2>/dev/null || { rm -rf "\$T"; git -C "\$R" worktree prune 2>/dev/null; }' EXIT
git worktree add -q --detach "\$T" ${Q_BASE} || exit 1
cd "\$T" || exit 1
for h in${Q_HEADS}; do git -c user.name=Workro -c user.email=workro.invalid merge -q --no-edit "\$h" || echo "CONFLICT \$h"; done
git rev-parse 'HEAD^{tree}'; echo suite_jobs=${Q_JOBS}
export PATH="\$HOME/.local/bin:\$PATH"
PYTHONPATH=src nice -n 10 timeout 1800 uv run -q --no-project --python /usr/bin/python3 --with pytest --with pytest-xdist pytest -n ${Q_JOBS} --dist loadfile -q -p no:cacheprovider -rfE tests --ignore=tests/test_workro_run.py 2>&1 | grep -E "passed|failed|FAILED|ERROR" | tail -10
PYTHONPATH=src nice -n 10 timeout 1800 uv run -q --no-project --python /usr/bin/python3 --with pytest pytest -q -p no:cacheprovider tests/test_workro_run.py 2>&1 | grep -E "passed|failed|FAILED|ERROR" | tail -5
python3 scripts/leak_scan.py >/dev/null; echo leak=\$?; echo suite_seconds=\$SECONDS
EOF
rc=$?
echo SUITE_DONE
exit "$rc"
