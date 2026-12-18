#!/usr/bin/env bash
set -euo pipefail

resolve_abs() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *) printf '%s/%s\n' "$PWD" "$1" ;;
  esac
}

validate_sha40() {
  if [[ ! "$1" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'merge-gate: expected a 40-hex SHA, got %q\n' "$1" >&2
    exit 2
  fi
}

setup_git_env() {
  export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=user.useConfigOnly GIT_CONFIG_VALUE_0=true
  unset EMAIL GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
}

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
  (
    unset GITHUB_OUTPUT GITHUB_ENV GITHUB_PATH GITHUB_STEP_SUMMARY WORKRO_GATE_RECORD WORKRO_GATE_TEST_RESULT
    "$pytest_python" -m pytest -q -p no:cacheprovider --color=no \
      --junitxml="$scratch/$phase.xml" "$@"
  ) > "$scratch/$phase.log" 2>&1 || rc=$?
  cat -- "$scratch/$phase.log" >&2
  summary="$(awk '/^[= ]*[0-9]+ (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)(, | in )/ { line = $0 } END { print line }' "$scratch/$phase.log")"
  summary="${summary//$'\r'/}"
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

run_build_mode() {
  local bundle_path="" output_path=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --bundle)
        if [[ $# -lt 2 ]]; then
          printf 'merge-gate: --bundle requires a path\n' >&2
          exit 2
        fi
        bundle_path="$(resolve_abs "$2")"
        shift 2
        ;;
      --output)
        if [[ $# -lt 2 ]]; then
          printf 'merge-gate: --output requires a path\n' >&2
          exit 2
        fi
        output_path="$(resolve_abs "$2")"
        shift 2
        ;;
      --)
        shift
        break
        ;;
      -*)
        printf 'merge-gate: unknown build option: %s\n' "$1" >&2
        exit 2
        ;;
      *)
        break
        ;;
    esac
  done

  if [[ -n "$bundle_path" ]]; then
    rm -f -- "$bundle_path"
  fi
  if [[ $# -lt 2 ]]; then
    printf 'Usage: %s --build [--bundle <path>] [--output <path>] <base_sha> <head_sha>...\n' "$0" >&2
    exit 2
  fi

  setup_git_env
  local sha
  for sha in "$@"; do
    validate_sha40 "$sha"
    if [[ "$(git cat-file -t "$sha" 2>/dev/null)" != commit ]]; then
      printf 'merge-gate: SHA is not an available commit: %s\n' "$sha" >&2
      exit 2
    fi
  done

  local base="$1"
  shift

  local git_common_dir
  git_common_dir="$(cd -- "$(git rev-parse --git-common-dir)" && pwd -P)"
  scratch="$(mktemp -d)"
  bundle_tmp=""
  cleanup() {
    local status=$?
    if [[ -n "$bundle_tmp" ]]; then
      rm -f -- "$bundle_tmp" || status=1
    fi
    rm -rf -- "$scratch" || status=1
    exit "$status"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  local stage="$scratch/stage"
  mkdir -p -- "$stage"
  git -C "$stage" init --quiet --template=
  printf '%s/objects\n' "$git_common_dir" > "$stage/.git/objects/info/alternates"
  git -C "$stage" -c core.hooksPath=/dev/null checkout --quiet --detach "$base"

  local current="$base" head merge_out tree=""
  for head in "$@"; do
    if ! merge_out="$(git -C "$stage" merge-tree --write-tree "$current" "$head")"; then
      printf 'merge-gate: merge failed for head %s\n' "$head" >&2
      exit 1
    fi
    tree="${merge_out%%$'\n'*}"
    if [[ ! "$tree" =~ ^[0-9a-fA-F]{40}$ ]]; then
      printf 'merge-gate: merge failed for head %s\n' "$head" >&2
      exit 1
    fi
    current="$(git -C "$stage" -c user.name=Workro -c user.email=workro \
      commit-tree "$tree" -p "$current" -p "$head" -m "merge-gate")"
  done
  tree="$(printf '%s' "$tree" | tr '[:upper:]' '[:lower:]')"

  if [[ -n "$bundle_path" ]]; then
    local snap
    snap="$(git -C "$stage" -c user.name=Workro -c user.email=workro \
      commit-tree "$tree" -m "merge-gate-tree")"
    git -C "$stage" update-ref refs/merge-gate/tree "$snap"
    bundle_tmp="$(mktemp "${bundle_path}.XXXXXX")"
    git -C "$stage" bundle create --quiet "$bundle_tmp" refs/merge-gate/tree
    mv -- "$bundle_tmp" "$bundle_path"
    bundle_tmp=""
  fi

  if [[ -n "$output_path" ]]; then
    printf 'tree_sha=%s\n' "$tree" >> "$output_path"
  fi
  printf '%s\n' "$tree"
}

run_test_mode() {
  local bundle_path="" expected_tree="" result_file=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --bundle)
        if [[ $# -lt 2 ]]; then
          printf 'merge-gate: --bundle requires a path\n' >&2
          exit 2
        fi
        bundle_path="$(resolve_abs "$2")"
        shift 2
        ;;
      --tree-sha)
        if [[ $# -lt 2 ]]; then
          printf 'merge-gate: --tree-sha requires a 40-hex SHA\n' >&2
          exit 2
        fi
        expected_tree="$2"
        shift 2
        ;;
      --result-file)
        if [[ $# -lt 2 ]]; then
          printf 'merge-gate: --result-file requires a path\n' >&2
          exit 2
        fi
        result_file="$(resolve_abs "$2")"
        shift 2
        ;;
      *)
        printf 'merge-gate: unknown test argument: %s\n' "$1" >&2
        exit 2
        ;;
    esac
  done

  if [[ -z "$bundle_path" || -z "$expected_tree" || -z "$result_file" ]]; then
    printf 'Usage: %s --test --bundle <path> --tree-sha <40-hex> --result-file <path>\n' "$0" >&2
    exit 2
  fi
  rm -f -- "$result_file"
  validate_sha40 "$expected_tree"
  expected_tree="$(printf '%s' "$expected_tree" | tr '[:upper:]' '[:lower:]')"
  if [[ -L "$bundle_path" || ! -f "$bundle_path" || ! -r "$bundle_path" ]]; then
    printf 'merge-gate: unreadable bundle: %s\n' "$bundle_path" >&2
    exit 2
  fi

  setup_git_env
  scratch="$(mktemp -d)"
  worktree="$scratch/tree"
  result_tmp=""
  cleanup() {
    local status=$?
    if [[ -n "$result_tmp" ]]; then
      rm -f -- "$result_tmp" || status=1
    fi
    rm -rf -- "$scratch" || status=1
    exit "$status"
  }
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  mkdir -p -- "$worktree"
  git -C "$worktree" init --quiet --template=
  local target_commit fetched_tree head_tree index_tree
  target_commit="$(git -C "$worktree" bundle unbundle "$bundle_path" | awk '$2 == "refs/merge-gate/tree" { print $1; exit }')"
  if [[ ! "$target_commit" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'merge-gate: bundle missing refs/merge-gate/tree\n' >&2
    exit 1
  fi
  fetched_tree="$(git -C "$worktree" rev-parse "${target_commit}^{tree}" | tr '[:upper:]' '[:lower:]')"
  if [[ "$fetched_tree" != "$expected_tree" ]]; then
    printf 'merge-gate: bundle tree %s does not match expected %s\n' "$fetched_tree" "$expected_tree" >&2
    exit 1
  fi
  git -C "$worktree" -c core.hooksPath=/dev/null checkout --quiet --detach "$target_commit"
  head_tree="$(git -C "$worktree" rev-parse 'HEAD^{tree}' | tr '[:upper:]' '[:lower:]')"
  index_tree="$(git -C "$worktree" write-tree | tr '[:upper:]' '[:lower:]')"
  if [[ "$head_tree" != "$expected_tree" || "$index_tree" != "$expected_tree" ]]; then
    printf 'merge-gate: checked-out tree does not match expected %s\n' "$expected_tree" >&2
    exit 1
  fi

  cd -- "$worktree"
  export PYTHONPATH=src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
  if command -v python >/dev/null 2>&1; then
    pytest_python=python
  else
    pytest_python=python3
  fi

  SECONDS=0
  local suite_rc=0 serial_rc=0 suite_summary serial_summary suite_seconds
  suite_summary="$(run_pytest suite -n auto --dist loadfile tests --ignore=tests/test_workro_run.py)" || suite_rc=$?
  serial_summary="$(run_pytest serial tests/test_workro_run.py)" || serial_rc=$?
  suite_seconds="$SECONDS"

  result_tmp="$(mktemp "${result_file}.XXXXXX")"
  printf 'suite_rc=%d\nserial_rc=%d\nsuite_seconds=%d\nsuite_summary=%s\nserial_summary=%s\n' \
    "$suite_rc" "$serial_rc" "$suite_seconds" "$suite_summary" "$serial_summary" > "$result_tmp"
  mv -- "$result_tmp" "$result_file"
  result_tmp=""

  (( suite_rc == 0 && serial_rc == 0 ))
}

if [[ $# -gt 0 ]]; then
  case "$1" in
    --build)
      shift
      run_build_mode "$@"
      exit $?
      ;;
    --test)
      shift
      run_test_mode "$@"
      exit $?
      ;;
  esac
fi

: "${WORKRO_GATE_RECORD:?set WORKRO_GATE_RECORD to the output file in an existing directory}"
record="$(resolve_abs "$WORKRO_GATE_RECORD")"
rm -f -- "$record"

if [[ $# -lt 2 ]]; then
  printf 'Usage: %s <base_sha> <head_sha>...\n' "$0" >&2
  exit 2
fi

setup_git_env
for sha in "$@"; do
  validate_sha40 "$sha"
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
