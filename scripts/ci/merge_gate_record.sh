#!/usr/bin/env bash
set -euo pipefail

resolve_abs() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *) printf '%s/%s\n' "$PWD" "$1" ;;
  esac
}

reject_control_lines() {
  local label="$1" value="$2"
  if [[ "$value" == *$'\n'* || "$value" == *$'\r'* ]]; then
    printf 'merge-gate-record: %s must be a single line\n' "$label" >&2
    exit 2
  fi
}

validate_sha40() {
  local label="$1" value="$2"
  if [[ ! "$value" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'merge-gate-record: %s must be a 40-hex SHA\n' "$label" >&2
    exit 2
  fi
}

validate_uint() {
  local label="$1" value="$2"
  if [[ ! "$value" =~ ^[0-9]+$ ]]; then
    printf 'merge-gate-record: %s must be a non-negative integer\n' "$label" >&2
    exit 2
  fi
}

has_failure_word() {
  printf '%s\n' "$1" | grep -Eiq '(^|[^[:alnum:]_])(failed|errors?|conflicts?)([^[:alnum:]_]|$)'
}

summary_is_green() {
  local line="$1"
  if printf '%s\n' "$line" | grep -Eq '^[[:space:]]*(leak=|suite_seconds=)'; then
    return 1
  fi
  if has_failure_word "$line"; then
    return 1
  fi
  printf '%s\n' "$line" | grep -Eq '(^|[^[:alnum:]_])[0-9]+[[:space:]]+passed([^[:alnum:]_]|$)'
}

: "${WORKRO_GATE_RECORD:?set WORKRO_GATE_RECORD to the output file in an existing directory}"
record="$(resolve_abs "$WORKRO_GATE_RECORD")"
rm -f -- "$record"

script_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
scanner="$(cd -- "$script_dir/.." && pwd -P)/leak_scan.py"

expected_tree=""
bundle_path=""
tree_dir=""
test_result_file=""
suite_summary=""
serial_summary=""
suite_seconds=""
suite_rc=""
serial_rc=""
has_inline_results=0
test_job_result="success"
base_sha=""
head_shas=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tree-sha)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --tree-sha requires a value\n' >&2; exit 2; }
      expected_tree="$2"
      shift 2
      ;;
    --bundle)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --bundle requires a path\n' >&2; exit 2; }
      bundle_path="$(resolve_abs "$2")"
      shift 2
      ;;
    --tree-dir)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --tree-dir requires a path\n' >&2; exit 2; }
      tree_dir="$(resolve_abs "$2")"
      shift 2
      ;;
    --test-result)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --test-result requires a path\n' >&2; exit 2; }
      test_result_file="$(resolve_abs "$2")"
      shift 2
      ;;
    --suite-summary)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --suite-summary requires a value\n' >&2; exit 2; }
      suite_summary="$2"
      has_inline_results=1
      shift 2
      ;;
    --serial-summary)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --serial-summary requires a value\n' >&2; exit 2; }
      serial_summary="$2"
      has_inline_results=1
      shift 2
      ;;
    --suite-seconds)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --suite-seconds requires a value\n' >&2; exit 2; }
      suite_seconds="$2"
      has_inline_results=1
      shift 2
      ;;
    --suite-rc)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --suite-rc requires a value\n' >&2; exit 2; }
      suite_rc="$2"
      has_inline_results=1
      shift 2
      ;;
    --serial-rc)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --serial-rc requires a value\n' >&2; exit 2; }
      serial_rc="$2"
      has_inline_results=1
      shift 2
      ;;
    --test-job-result)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --test-job-result requires a value\n' >&2; exit 2; }
      test_job_result="$2"
      shift 2
      ;;
    --scanner)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --scanner requires a path\n' >&2; exit 2; }
      scanner="$(resolve_abs "$2")"
      shift 2
      ;;
    --base-sha)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --base-sha requires a value\n' >&2; exit 2; }
      base_sha="$2"
      shift 2
      ;;
    --head-shas)
      [[ $# -ge 2 ]] || { printf 'merge-gate-record: --head-shas requires a value\n' >&2; exit 2; }
      head_shas="$2"
      shift 2
      ;;
    *)
      printf 'merge-gate-record: unknown argument: %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

validate_sha40 "--tree-sha" "$expected_tree"
expected_tree="$(printf '%s' "$expected_tree" | tr '[:upper:]' '[:lower:]')"

if [[ -n "$bundle_path" && -n "$tree_dir" ]] || [[ -z "$bundle_path" && -z "$tree_dir" ]]; then
  printf 'merge-gate-record: specify exactly one of --bundle or --tree-dir\n' >&2
  exit 2
fi
if [[ -n "$bundle_path" ]] && [[ -L "$bundle_path" || ! -f "$bundle_path" || ! -r "$bundle_path" ]]; then
  printf 'merge-gate-record: unreadable bundle: %s\n' "$bundle_path" >&2
  exit 2
fi
if [[ -n "$tree_dir" ]] && [[ -L "$tree_dir" || ! -d "$tree_dir" ]]; then
  printf 'merge-gate-record: invalid tree directory: %s\n' "$tree_dir" >&2
  exit 2
fi
if [[ -L "$scanner" || ! -f "$scanner" || ! -r "$scanner" ]]; then
  printf 'merge-gate-record: unreadable base leak scanner: %s\n' "$scanner" >&2
  exit 2
fi
reject_control_lines "--test-job-result" "$test_job_result"

if [[ -n "$base_sha" ]]; then
  validate_sha40 "--base-sha" "$base_sha"
  base_sha="$(printf '%s' "$base_sha" | tr '[:upper:]' '[:lower:]')"
fi
if [[ -n "$head_shas" ]]; then
  reject_control_lines "--head-shas" "$head_shas"
  read -r -a parsed_heads <<< "$head_shas"
  if (( ${#parsed_heads[@]} == 0 )); then
    printf 'merge-gate-record: --head-shas must contain at least one 40-hex SHA\n' >&2
    exit 2
  fi
  for sha in "${parsed_heads[@]}"; do
    validate_sha40 "--head-shas entry" "$sha"
  done
  head_shas="${parsed_heads[*]}"
fi

if [[ -n "$test_result_file" && "$has_inline_results" -eq 1 ]]; then
  printf 'merge-gate-record: cannot combine --test-result with inline test result flags\n' >&2
  exit 2
fi

if [[ -n "$test_result_file" ]]; then
  if [[ -L "$test_result_file" || ! -f "$test_result_file" || ! -r "$test_result_file" ]]; then
    printf 'merge-gate-record: missing or unreadable test result file: %s\n' "$test_result_file" >&2
    exit 1
  fi
  seen_suite_rc=0 seen_serial_rc=0 seen_suite_seconds=0 seen_suite_summary=0 seen_serial_summary=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == *$'\r'* ]]; then
      printf 'merge-gate-record: test result contains carriage return\n' >&2
      exit 1
    fi
    if [[ "$line" != *=* ]]; then
      printf 'merge-gate-record: malformed test result line\n' >&2
      exit 1
    fi
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      suite_rc)
        (( seen_suite_rc == 0 )) || { printf 'merge-gate-record: duplicate suite_rc\n' >&2; exit 1; }
        suite_rc="$val"
        seen_suite_rc=1
        ;;
      serial_rc)
        (( seen_serial_rc == 0 )) || { printf 'merge-gate-record: duplicate serial_rc\n' >&2; exit 1; }
        serial_rc="$val"
        seen_serial_rc=1
        ;;
      suite_seconds)
        (( seen_suite_seconds == 0 )) || { printf 'merge-gate-record: duplicate suite_seconds\n' >&2; exit 1; }
        suite_seconds="$val"
        seen_suite_seconds=1
        ;;
      suite_summary)
        (( seen_suite_summary == 0 )) || { printf 'merge-gate-record: duplicate suite_summary\n' >&2; exit 1; }
        suite_summary="$val"
        seen_suite_summary=1
        ;;
      serial_summary)
        (( seen_serial_summary == 0 )) || { printf 'merge-gate-record: duplicate serial_summary\n' >&2; exit 1; }
        serial_summary="$val"
        seen_serial_summary=1
        ;;
      *)
        printf 'merge-gate-record: unexpected test result key: %s\n' "$key" >&2
        exit 1
        ;;
    esac
  done < "$test_result_file"
  if (( seen_suite_rc == 0 || seen_serial_rc == 0 || seen_suite_seconds == 0 || seen_suite_summary == 0 || seen_serial_summary == 0 )); then
    printf 'merge-gate-record: incomplete test result file\n' >&2
    exit 1
  fi
else
  if [[ -z "$suite_summary" || -z "$serial_summary" || -z "$suite_seconds" ]]; then
    printf 'merge-gate-record: require --test-result or --suite-summary, --serial-summary, and --suite-seconds\n' >&2
    exit 2
  fi
  suite_rc="${suite_rc:-0}"
  serial_rc="${serial_rc:-0}"
fi

reject_control_lines "suite_summary" "$suite_summary"
reject_control_lines "serial_summary" "$serial_summary"
if [[ -z "$suite_summary" || -z "$serial_summary" ]]; then
  printf 'merge-gate-record: suite_summary and serial_summary must be non-empty\n' >&2
  exit 1
fi
validate_uint "suite_rc" "$suite_rc"
validate_uint "serial_rc" "$serial_rc"
validate_uint "suite_seconds" "$suite_seconds"
suite_rc=$((10#$suite_rc))
serial_rc=$((10#$serial_rc))
suite_seconds=$((10#$suite_seconds))

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=user.useConfigOnly GIT_CONFIG_VALUE_0=true
unset EMAIL GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL

scratch="$(mktemp -d)"
scan_dir="$scratch/tree"
record_tmp=""
cleanup() {
  local status=$?
  if [[ -n "$record_tmp" ]]; then
    rm -f -- "$record_tmp" || status=1
  fi
  if [[ -d "$scan_dir" ]]; then
    find "$scan_dir" ! -type l -exec chmod u+w {} + 2>/dev/null || true
  fi
  rm -rf -- "$scratch" || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -p -- "$scan_dir"
git -C "$scan_dir" init --quiet --template=
if [[ -n "$bundle_path" ]]; then
  target_commit="$(git -C "$scan_dir" bundle unbundle "$bundle_path" | awk '$2 == "refs/merge-gate/tree" { print $1; exit }')"
  if [[ ! "$target_commit" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf 'merge-gate-record: bundle missing refs/merge-gate/tree\n' >&2
    exit 1
  fi
else
  git -C "$scan_dir" fetch --quiet --no-tags "$tree_dir" HEAD
  target_commit="FETCH_HEAD"
fi

fetched_tree="$(git -C "$scan_dir" rev-parse "${target_commit}^{tree}" | tr '[:upper:]' '[:lower:]')"
if [[ "$fetched_tree" != "$expected_tree" ]]; then
  printf 'merge-gate-record: merged tree %s does not match expected %s\n' "$fetched_tree" "$expected_tree" >&2
  exit 1
fi

git -C "$scan_dir" -c core.hooksPath=/dev/null read-tree "$target_commit"
git -C "$scan_dir" -c core.hooksPath=/dev/null checkout-index -a
index_tree="$(git -C "$scan_dir" write-tree | tr '[:upper:]' '[:lower:]')"
if [[ "$index_tree" != "$expected_tree" ]]; then
  printf 'merge-gate-record: materialized tree %s does not match expected %s\n' "$index_tree" "$expected_tree" >&2
  exit 1
fi

# Make the merged tree copy read-only before running the base leak scanner.
find "$scan_dir" -depth ! -type l -exec chmod a-w {} +

leak_rc=0
(
  cd -- "$scan_dir"
  unset PYTHONPATH GITHUB_OUTPUT GITHUB_ENV GITHUB_PATH GITHUB_STEP_SUMMARY WORKRO_GATE_RECORD
  python3 -I -B "$scanner"
) || leak_rc=$?

overall_ok=1
if (( suite_rc != 0 )); then
  overall_ok=0
  if ! has_failure_word "$suite_summary"; then
    suite_summary="$suite_summary (failed: exit=$suite_rc)"
  fi
elif ! summary_is_green "$suite_summary"; then
  overall_ok=0
  if ! has_failure_word "$suite_summary"; then
    suite_summary="$suite_summary (failed: invalid suite summary)"
  fi
fi

if (( serial_rc != 0 )); then
  overall_ok=0
  if ! has_failure_word "$serial_summary"; then
    serial_summary="$serial_summary (failed: exit=$serial_rc)"
  fi
elif ! summary_is_green "$serial_summary"; then
  overall_ok=0
  if ! has_failure_word "$serial_summary"; then
    serial_summary="$serial_summary (failed: invalid serial summary)"
  fi
fi

if [[ "$test_job_result" != "success" ]]; then
  overall_ok=0
  if ! has_failure_word "$suite_summary" && ! has_failure_word "$serial_summary"; then
    suite_summary="$suite_summary (failed: test job $test_job_result)"
  fi
fi

if (( leak_rc != 0 )); then
  overall_ok=0
fi

record_tmp="$(mktemp "${record}.XXXXXX")"
printf '%s\n%s\n%s\nleak=%d\nsuite_seconds=%d\n' \
  "$expected_tree" "$suite_summary" "$serial_summary" "$leak_rc" "$suite_seconds" > "$record_tmp"
mv -- "$record_tmp" "$record"
record_tmp=""

if [[ -n "$base_sha" || -n "$head_shas" ]]; then
  printf 'merge-gate-record: base=%s heads=%s tree=%s\n' "$base_sha" "$head_shas" "$expected_tree" >&2
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" && ! -L "$GITHUB_STEP_SUMMARY" ]]; then
    {
      printf '### Merge gate record\n\n'
      printf -- '- `base_sha`: `%s`\n' "$base_sha"
      printf -- '- `head_shas`: `%s`\n' "$head_shas"
      printf -- '- `tree_sha`: `%s`\n' "$expected_tree"
      printf -- '- `leak`: `%d`\n' "$leak_rc"
      printf -- '- `suite_seconds`: `%d`\n' "$suite_seconds"
    } >> "$GITHUB_STEP_SUMMARY"
  fi
fi

(( overall_ok == 1 ))
