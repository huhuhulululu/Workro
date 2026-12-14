#!/usr/bin/env bash
# scripts/ci/run-full-suite.sh — Full-suite merge-gate entry point.
# Mirrors .github/workflows/ci.yml full-suite test set, JUnit skip check, and leak scan.
# Compatible with bash 3.2 / BSD tools on macOS and Linux.

set -euo pipefail

if [ "$#" -gt 0 ]; then
  printf 'Usage: %s\n' "$0" >&2
  printf 'Override parallelism with WORKRO_SUITE_JOBS=<positive-int>.\n' >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd -P)"

is_pos_int() {
  case "${1:-}" in
    ''|0*|*[!0-9]*) return 1 ;;
    *) return 0 ;;
  esac
}

detect_cpu_count() {
  local raw=""
  if command -v nproc >/dev/null 2>&1; then
    raw="$(nproc 2>/dev/null | tr -d '[:space:]' || true)"
    if is_pos_int "$raw"; then
      JOBS="$raw"
      return 0
    fi
  fi
  if command -v getconf >/dev/null 2>&1; then
    raw="$(getconf _NPROCESSORS_ONLN 2>/dev/null | tr -d '[:space:]' || true)"
    if is_pos_int "$raw"; then
      JOBS="$raw"
      return 0
    fi
  fi
  if command -v sysctl >/dev/null 2>&1; then
    raw="$(sysctl -n hw.ncpu 2>/dev/null | tr -d '[:space:]' || true)"
    if is_pos_int "$raw"; then
      JOBS="$raw"
      return 0
    fi
  fi
  return 1
}

JOBS=""
if [ -n "${WORKRO_SUITE_JOBS:-}" ]; then
  if ! is_pos_int "$WORKRO_SUITE_JOBS"; then
    printf 'run-full-suite: WORKRO_SUITE_JOBS must be a positive integer (got %s)\n' "$WORKRO_SUITE_JOBS" >&2
    exit 2
  fi
  JOBS="$WORKRO_SUITE_JOBS"
else
  if ! detect_cpu_count; then
    printf 'run-full-suite: unable to detect CPU count; set WORKRO_SUITE_JOBS\n' >&2
    exit 1
  fi
fi

if command -v python >/dev/null 2>&1; then
  PYTEST_PYTHON="python"
elif command -v python3 >/dev/null 2>&1; then
  PYTEST_PYTHON="python3"
else
  printf 'run-full-suite: python or python3 not found on PATH\n' >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  printf 'run-full-suite: python3 not found on PATH\n' >&2
  exit 1
fi

cd -- "$REPO_ROOT"

export PYTHONPATH="src"
export PYTHONUNBUFFERED="1"
export PYTHONDONTWRITEBYTECODE="1"

TMP_BASE="${TMPDIR:-/tmp}"
TMP_BASE="${TMP_BASE%/}"
if [ -z "$TMP_BASE" ]; then
  TMP_BASE="/tmp"
fi
REPORTS_DIR="$(mktemp -d "${TMP_BASE}/workro-full-suite.XXXXXX")"

cleanup() {
  if [ -n "${REPORTS_DIR:-}" ] && [ -d "$REPORTS_DIR" ]; then
    rm -rf -- "$REPORTS_DIR"
  fi
}
trap cleanup EXIT

run_phase() {
  local name="$1"
  shift
  local start_s="$SECONDS"
  local rc=0
  "$@" || rc=$?
  local elapsed_s="$((SECONDS - start_s))"
  if [ "$rc" -ne 0 ]; then
    printf '[run-full-suite] phase=%s status=fail exit=%s elapsed=%ss\n' "$name" "$rc" "$elapsed_s" >&2
    exit "$rc"
  fi
  printf '[run-full-suite] phase=%s status=ok elapsed=%ss\n' "$name" "$elapsed_s"
}

check_junit_skips() {
  python3 -I -B - "$@" <<'PY'
import sys
import xml.etree.ElementTree as ET

reports = sys.argv[1:]
if not reports:
    sys.exit("CI FAIL: missing junit reports")
for report in reports:
    try:
        cases = ET.parse(report).findall(".//testcase")
    except (OSError, ET.ParseError) as exc:
        sys.exit(f"CI FAIL: unreadable junit report {report}: {exc}")
    if not cases:
        sys.exit("CI FAIL: no tests were executed")
    unexpected = [
        f"{case.get('classname')}.{case.get('name')}"
        for case in cases
        for skip in case.findall("skipped")
        if skip.get("type") != "pytest.xfail"
    ]
    if unexpected:
        sys.exit("CI FAIL: skipped tests are forbidden: " + ", ".join(unexpected))
PY
}

SECONDS=0
PARALLEL_XML="${REPORTS_DIR}/parallel.xml"
SERIAL_XML="${REPORTS_DIR}/serial.xml"

run_phase parallel_pytest \
  "$PYTEST_PYTHON" -m pytest -n "$JOBS" --dist loadfile -q tests \
  --ignore=tests/test_workro_run.py \
  --junitxml="$PARALLEL_XML"

run_phase serial_pytest \
  "$PYTEST_PYTHON" -m pytest -q tests/test_workro_run.py \
  --junitxml="$SERIAL_XML"

run_phase junit_skip_check \
  check_junit_skips "$PARALLEL_XML" "$SERIAL_XML"

run_phase leak_scan \
  python3 -I -B scripts/leak_scan.py

printf '[run-full-suite] phase=total status=ok jobs=%s elapsed=%ss\n' "$JOBS" "$SECONDS"
