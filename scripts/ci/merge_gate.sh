#!/usr/bin/env bash
set -euo pipefail

: "${WORKRO_GATE_RECORD:?set WORKRO_GATE_RECORD to the output file in an existing directory}"
record="$WORKRO_GATE_RECORD"
case "$record" in
  /*) ;;
  *) record="$PWD/$record" ;;
esac
rm -f -- "$record"

if [[ $# -lt 2 ]]; then
  printf 'Usage: %s <base_sha> <head_sha>...\n' "$0" >&2
  exit 2
fi

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=user.useConfigOnly GIT_CONFIG_VALUE_0=true
unset EMAIL GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
for sha in "$@"; do
  if [[ ! "$sha" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'merge-gate: expected a 40-hex SHA, got %q\n' "$sha" >&2
    exit 2
  fi
  if [[ "$(git cat-file -t "$sha" 2>/dev/null)" != commit ]]; then
    printf 'merge-gate: SHA is not an available commit: %s\n' "$sha" >&2
    exit 2
  fi
done
base="$1"
shift

repo="$(git rev-parse --show-toplevel)"
scratch="$(mktemp -d)"
worktree="$scratch/tree"
record_tmp=""
cleanup() {
  local status=$?
  if [[ -n "$record_tmp" ]]; then
    rm -f -- "$record_tmp" || status=1
  fi
  if [[ -e "$worktree/.git" ]]; then
    git -C "$repo" worktree remove --force "$worktree" || exit 1
  fi
  rm -rf -- "$scratch" || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

git worktree add --quiet --detach "$worktree" "$base"
cd -- "$worktree"
for head in "$@"; do
  if ! git -c user.name=Workro -c user.email=workro merge --no-edit "$head"; then
    printf 'merge-gate: merge failed for head %s\n' "$head" >&2
    exit 1
  fi
done
tree="$(git rev-parse 'HEAD^{tree}')"

export PYTHONPATH=src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
if command -v python >/dev/null 2>&1; then
  pytest_python=python
else
  pytest_python=python3
fi

check_junit_skips() {
  python3 -I -B - "$1" <<'PY'
import sys
import xml.etree.ElementTree as ET

try:
    cases = ET.parse(sys.argv[1]).findall('.//testcase')
except (OSError, ET.ParseError) as exc:
    sys.exit(f'CI FAIL: unreadable junit report: {exc}')
if not cases:
    sys.exit('CI FAIL: no tests were executed')
unexpected = [
    f"{case.get('classname')}.{case.get('name')}"
    for case in cases
    for skip in case.findall('skipped')
    if skip.get('type') != 'pytest.xfail'
]
if unexpected:
    sys.exit('CI FAIL: skipped tests are forbidden: ' + ', '.join(unexpected))
PY
}

run_pytest() {
  local phase="$1" rc=0 summary
  shift
  "$pytest_python" -m pytest -q -p no:cacheprovider --color=no \
    --junitxml="$scratch/$phase.xml" "$@" > "$scratch/$phase.log" 2>&1 || rc=$?
  cat -- "$scratch/$phase.log" >&2
  summary="$(awk '/^[= ]*[0-9]+ (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)(, | in )/ { line = $0 } END { print line }' "$scratch/$phase.log")"
  if [[ -z "$summary" ]]; then
    printf '%s failed (missing pytest summary, exit=%s)\n' "$phase" "$rc"
    return 1
  fi
  if [[ "$rc" -ne 0 ]]; then
    if [[ ! "$summary" =~ [0-9]+[[:space:]](failed|errors?) ]]; then
      summary="$summary (failed: pytest exit=$rc)"
    fi
  elif ! check_junit_skips "$scratch/$phase.xml"; then
    summary="$summary (failed: JUnit check)"
    rc=1
  fi
  printf '%s\n' "$summary"
  return "$rc"
}

SECONDS=0
suite_rc=0 serial_rc=0 leak_rc=0
suite_summary="$(run_pytest suite -n auto --dist loadfile tests --ignore=tests/test_workro_run.py)" || suite_rc=$?
serial_summary="$(run_pytest serial tests/test_workro_run.py)" || serial_rc=$?
python3 -I -B scripts/leak_scan.py || leak_rc=$?
suite_seconds="$SECONDS"

record_tmp="$(mktemp "${record}.XXXXXX")"
printf '%s\n%s\n%s\nleak=%d\nsuite_seconds=%d\n' \
  "$tree" "$suite_summary" "$serial_summary" "$leak_rc" "$suite_seconds" > "$record_tmp"
mv -- "$record_tmp" "$record"
record_tmp=""

(( suite_rc == 0 && serial_rc == 0 && leak_rc == 0 ))
