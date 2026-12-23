#!/usr/bin/env bash
set -euo pipefail

# With WORKRO_GATE_MODE unset this is the one-machine gate. The hosted fan-out sets it to
# indexes, plan, part, or join. The next two assignments are the only fan-out definition.
PART_COUNT=8
SERIAL_INDEXES=(0 1)
# A timed whole file that needs its own part gets a line "# weight <path> <positive-integer>".
# gate-weights: start
# gate-weights: end

# Judge with this file only, never with a copy from the merged tree.
script="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/$(basename -- "${BASH_SOURCE[0]}")"

refuse_input() {
  join_failure="merge-gate: $1"
  if [[ "$mode" == join ]]; then
    exit 2  # The exit trap publishes and prints the reason.
  fi
  printf '%s\n' "$join_failure" >&2
  exit 2
}

require_env() {
  local name
  for name in "$@"; do
    [[ -n "${!name:-}" ]] || refuse_input "set $name"
  done
}

absolute() {
  case "$1" in
    /*) printf '%s\n' "$1" ;;
    *) printf '%s\n' "$PWD/$1" ;;
  esac
}

mode=""
if [[ -n "${WORKRO_GATE_MODE+set}" ]]; then
  mode="$WORKRO_GATE_MODE"
  case "$mode" in
    indexes | plan | part | join) ;;
    *) refuse_input "unknown WORKRO_GATE_MODE" ;;
  esac
fi

if [[ "$mode" == indexes ]]; then
  [[ $# -eq 0 ]] || refuse_input "indexes mode takes no arguments"
  indexes=""
  for (( index = 0; index < PART_COUNT; index++ )); do
    indexes="$indexes${indexes:+,}$index"
  done
  printf '[%s]\n' "$indexes"
  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    printf 'parts=[%s]\n' "$indexes" >> "$GITHUB_OUTPUT"
  fi
  exit 0
fi

if [[ -z "$mode" || "$mode" == join ]]; then
  : "${WORKRO_GATE_RECORD:?set WORKRO_GATE_RECORD to the output file in an existing directory}"
  record="$(absolute "$WORKRO_GATE_RECORD")"
  rm -f -- "$record"
fi

publish_record() {
  record_tmp="$(mktemp "${record}.XXXXXX")"
  cat > "$record_tmp"
  mv -- "$record_tmp" "$record"
  record_tmp=""
}

record_tmp="" scratch="" worktree=""
join_failure="merge-gate: join did not finish"
cleanup() {
  local status=$?
  if [[ -n "$record_tmp" ]]; then
    rm -f -- "$record_tmp" || status=1
  fi
  if [[ -n "$worktree" && -e "$worktree/.git" ]]; then
    if ! git -C "$repo" worktree remove --force "$worktree"; then
      scratch=""  # Git still owns this directory.
      join_failure="merge-gate: could not remove the temporary worktree"
      status=1
    fi
  fi
  if [[ -n "$scratch" ]]; then
    rm -rf -- "$scratch" || status=1
  fi
  if [[ "$mode" == join && "$status" -ne 0 ]]; then
    publish_record <<< "$join_failure"
    printf '%s\n' "$join_failure" >&2
  fi
  exit "$status"
}
trap cleanup EXIT

if [[ -n "$mode" ]]; then
  require_env WORKRO_GATE_PLAN WORKRO_GATE_RUN_ID WORKRO_GATE_RUN_ATTEMPT
  plan="$(absolute "$WORKRO_GATE_PLAN")"
  run_id="$WORKRO_GATE_RUN_ID"
  run_attempt="$WORKRO_GATE_RUN_ATTEMPT"
  if [[ "$mode" == plan ]]; then
    rm -f -- "$plan" "$plan.started"
  else
    require_env WORKRO_GATE_RESULTS
    results="$(absolute "$WORKRO_GATE_RESULTS")"
  fi
  require_env WORKRO_GATE_STARTED_AT
  [[ "$WORKRO_GATE_STARTED_AT" =~ ^(0|[1-9][0-9]*)$ ]] || refuse_input "WORKRO_GATE_STARTED_AT is not an epoch"
  if [[ "$mode" == part ]]; then
    require_env WORKRO_GATE_PART
    part="$WORKRO_GATE_PART"
    if [[ ! "$part" =~ ^(0|[1-9][0-9]{0,3})$ ]] || (( part >= PART_COUNT )); then
      refuse_input "WORKRO_GATE_PART is not a part index"
    fi
  fi
  [[ "$run_id" =~ ^[0-9A-Za-z._-]+$ ]] || refuse_input "WORKRO_GATE_RUN_ID is not a run id"
  [[ "$run_attempt" =~ ^[1-9][0-9]*$ ]] || refuse_input "WORKRO_GATE_RUN_ATTEMPT is not a run attempt"
fi

if [[ "$mode" == part ]]; then
  mkdir -p -- "$results"
  # Claim the index before merging. A lost writer keeps its claim, and a
  # duplicate leaves evidence that survives publication by the first writer.
  claim="$results/$part.running"
  if ! mkdir -- "$claim" || [[ -e "$results/$part.json" || -L "$results/$part.json" ]]; then
    touch -- "$results/$part.repeated"
    printf 'merge-gate: repeated part %s\n' "$part" >&2
    exit 1
  fi
fi

if [[ $# -lt 2 ]]; then
  join_failure="merge-gate: expected a base SHA and at least one head SHA"
  printf 'Usage: %s <base_sha> <head_sha>...\n' "$0" >&2
  exit 2
fi

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=user.useConfigOnly GIT_CONFIG_VALUE_0=true
unset EMAIL GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
for sha in "$@"; do
  if [[ ! "$sha" =~ ^[0-9a-fA-F]{40}$ ]]; then
    printf -v diagnostic 'expected a 40-hex SHA, got %q' "$sha"
    refuse_input "$diagnostic"
  fi
  if [[ "$(git cat-file -t "$sha" 2>/dev/null)" != commit ]]; then
    refuse_input "SHA is not an available commit: $sha"
  fi
done
base="$1"
shift

repo="$(git rev-parse --show-toplevel)"
scratch="$(mktemp -d)"
worktree="$scratch/tree"
tree=""
suite_rc=0 serial_rc=0 leak_rc=0
suite_summary="" serial_summary="" leak_ran=0
# A cancelled part must not leave a passing result behind.
on_signal() {
  trap '' HUP INT TERM
  if [[ "$mode" == part && -n "$tree" ]]; then
    write_result cancelled || true
  fi
  exit "$1"
}
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

# Plan, share, result, and join rules of the hosted fan-out.
gate_python() {
  python3 -I -B - "$script" "$PART_COUNT" "${SERIAL_INDEXES[*]}" "$@" <<'PY'
from collections import Counter
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

SCRIPT, PART_COUNT, SERIAL, COMMAND = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
SERIAL = [int(index) for index in SERIAL.split()]
FILE_INDEXES = [index for index in range(PART_COUNT) if index not in SERIAL]
LEAK_INDEX = min(FILE_INDEXES)
SERIAL_FILE = 'tests/test_workro_run.py'
TREE = re.compile(r'[0-9a-f]{40}')
# Same expression as GATE_SUMMARY in src/workro/ship.py.
SUMMARY = re.compile(r'[1-9][0-9]* passed(?:, [1-9][0-9]* (?:deselected|warnings?))*'
                     r' in [0-9]+\.[0-9]{2}s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?')


class Refused(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def is_int(value):
    return type(value) is int


def is_strings(value):
    return type(value) is list and all(type(item) is str for item in value)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n'


def write_atomic(path, value):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(canonical(value))
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def read_canonical(path, label, fields):
    try:
        text = Path(path).read_bytes().decode('utf-8')
        value = json.loads(text)
        same = canonical(value) == text
    except (OSError, ValueError, RecursionError):
        raise Refused(f'{label} is missing or unreadable')
    require(same and type(value) is dict and set(value) == set(fields), f'{label} is not the canonical form')
    return value


def pair(node_id):
    pieces = node_id.split('::')
    require(len(pieces) >= 2 and all(pieces) and pieces[0].endswith('.py'), f'unreadable node id {node_id!r}')
    return '.'.join([pieces[0][:-3].replace('/', '.'), *pieces[1:-1]]), pieces[-1]


def file_of(node_id):
    return node_id.split('::')[0]


def read_weights():
    lines = Path(SCRIPT).read_text(encoding='utf-8').splitlines()
    start, end = '# gate-weights: start', '# gate-weights: end'
    require(lines.count(start) == lines.count(end) == 1 and lines.index(start) < lines.index(end),
            'the weight table markers are unreadable')
    weights = {}
    for line in lines[lines.index(start) + 1:lines.index(end)]:
        match = re.fullmatch(r'# weight (tests/\S+\.py) ([1-9][0-9]*)', line)
        require(match and match[1] != SERIAL_FILE and match[1] not in weights, f'bad weight line {line!r}')
        weights[match[1]] = int(match[2])
    return weights


def pack(collected, weights):
    parts = [{'index': index, 'files': [], 'cases': [], 'leak': index == LEAK_INDEX} for index in range(PART_COUNT)]
    serial = [node_id for node_id in collected if file_of(node_id) == SERIAL_FILE]
    for number, node_id in enumerate(serial):
        parts[SERIAL[number % len(SERIAL)]]['cases'].append(node_id)
    counts = Counter(file_of(node_id) for node_id in collected)
    costs = {path: weights.get(path, count) for path, count in counts.items() if path != SERIAL_FILE}
    load = dict.fromkeys(FILE_INDEXES, 0)
    for path in sorted(costs, key=lambda item: (-costs[item], item)):
        index = min(FILE_INDEXES, key=lambda item: (load[item], item))
        parts[index]['files'].append(path)
        load[index] += costs[path]
    for part in parts:
        part['files'].sort()
    return dict(counts), parts


def check_plan(plan):
    require(type(plan['tree']) is str and TREE.fullmatch(plan['tree']), 'plan tree is unreadable')
    require(is_int(plan['part_count']) and plan['part_count'] == PART_COUNT, 'plan part count is wrong')
    collected, files, parts = plan['collected'], plan['files'], plan['parts']
    require(is_strings(collected) and collected, 'plan collected no tests')
    require(collected == sorted(set(collected)), 'plan node ids are repeated or unsorted')
    require(max(Counter(map(pair, collected)).values()) == 1, 'plan node ids share a JUnit identity')
    require(type(files) is dict and all(map(is_int, files.values()))
            and files == Counter(map(file_of, collected)), 'plan files do not match its node ids')
    require(type(parts) is list and len(parts) == PART_COUNT, 'plan part list is incomplete')
    planned_files, planned_cases = [], []
    for index, part in enumerate(parts):
        require(type(part) is dict and set(part) == {'index', 'files', 'cases', 'leak'}
                and is_int(part['index']) and part['index'] == index
                and is_strings(part['files']) and is_strings(part['cases']), f'plan part {index} is unreadable')
        require(part['files'] == sorted(part['files']) and part['cases'] == sorted(part['cases']),
                f'plan part {index} is unsorted')
        require(part['leak'] is (index == LEAK_INDEX), f'plan part {index} has the wrong leak flag')
        require(not (part['files'] if index in SERIAL else part['cases']), f'plan part {index} has the wrong kind')
        planned_files += part['files']
        planned_cases += part['cases']
    require(sorted(planned_files) == sorted(set(files) - {SERIAL_FILE}), 'plan files are not a partition')
    require(sorted(planned_cases) == [node_id for node_id in collected if file_of(node_id) == SERIAL_FILE],
            'plan serial cases are not a partition')


def read_plan(path, run_id, attempt, tree):
    plan = read_canonical(path, 'plan', ('tree', 'run_id', 'run_attempt', 'part_count', 'files', 'collected', 'parts'))
    require((plan['run_id'], plan['run_attempt']) == (run_id, attempt), 'plan is from another run or attempt')
    require(plan['tree'] == tree, 'merged tree differs from the plan tree')
    check_plan(plan)
    return plan


def write_plan(path, run_id, attempt, tree, started_at, log):
    lines = Path(log).read_text(encoding='utf-8').splitlines()
    collected = sorted(line for line in lines if '::' in line)
    for node_id in collected:
        pair(node_id)
    files, parts = pack(collected, read_weights())
    plan = {'tree': tree, 'run_id': run_id, 'run_attempt': attempt, 'part_count': PART_COUNT,
            'files': files, 'collected': collected, 'parts': parts}
    check_plan(plan)
    write_atomic(path + '.started', {'run_id': run_id, 'run_attempt': attempt, 'started_at': int(started_at)})
    write_atomic(path, plan)


def write_share(path, run_id, attempt, tree, index, scratch):
    part = read_plan(path, run_id, attempt, tree)['parts'][int(index)]
    scratch = Path(scratch)
    (scratch / 'share').write_bytes(b''.join(item.encode() + b'\0' for item in part['files'] + part['cases']))
    if part['cases']:
        (scratch / 'share-is-serial').touch()
    if part['leak']:
        (scratch / 'share-has-leak').touch()


def skip_type(case):
    kinds = [skip.get('type') or '' for skip in case.findall('skipped')]
    return next((kind for kind in kinds if kind != 'pytest.xfail'), kinds[0] if kinds else False)


def write_result(path, run_id, attempt, index, tree, status, suite, serial, leak_ran, leak_rc, *reports):
    junit = []
    for report in reports:
        try:
            cases = ET.parse(report).findall('.//testcase')
        except (OSError, ET.ParseError):
            require(status != 'passed' or not os.path.lexists(report), 'unreadable junit report')
            continue
        junit += [{'classname': case.get('classname') or '', 'name': case.get('name') or '',
                   'skipped': skip_type(case)} for case in cases]
    # On the leak index, -1 says the scan never ran; it is not an exit code and stays red.
    leak = None if int(index) != LEAK_INDEX else int(leak_rc) if leak_ran == '1' else -1
    write_atomic(path, {
        'run_id': run_id, 'run_attempt': attempt, 'index': int(index), 'tree': tree, 'status': status,
        'suite_summary': suite or None, 'serial_summary': serial or None, 'finished_at': int(time.time()),
        'leak': leak, 'junit': junit,
    })


def check_result(result, part, run_id, attempt, tree, ids):
    index = part['index']
    label = f'part {index}'
    require((result['run_id'], result['run_attempt']) == (run_id, attempt), f'{label} is from another run or attempt')
    require(is_int(result['index']) and result['index'] == index, f'{label} carries another index')
    require(result['tree'] == tree, f'{label} ran another tree')
    require(result['status'] == 'passed', f'{label} did not pass')
    require(is_int(result['finished_at']), f'{label} has no finish time')
    leak = result['leak']
    require(is_int(leak) and leak == 0 if index == LEAK_INDEX else leak is None, f'{label} leak scan is not clean')
    junit = result['junit']
    require(type(junit) is list and all(
        type(case) is dict and set(case) == {'classname', 'name', 'skipped'}
        and type(case['classname']) is str and type(case['name']) is str for case in junit
    ), f'{label} JUnit cases are unreadable')
    require(all(case['skipped'] is False or case['skipped'] == 'pytest.xfail' for case in junit),
            f'{label} skipped a test')
    ran = Counter((case['classname'], case['name']) for case in junit)
    require(ran == Counter(map(pair, ids)), f'{label} JUnit cases are not exactly its assigned tests')
    used, unused = ('serial_summary', 'suite_summary') if part['cases'] else ('suite_summary', 'serial_summary')
    require(result[unused] is None, f'{label} has an unexpected summary')
    if ids:
        require(type(result[used]) is str and SUMMARY.fullmatch(result[used]), f'{label} has no passing summary')
    else:
        require(result[used] is None, f'{label} has a summary for an empty share')
    return ran


def sum_summaries(summaries, label):
    require(summaries, f'no {label} tests ran')
    totals, seconds = Counter(), Decimal(0)
    for summary in summaries:
        for count, word in re.findall(r'([0-9]+) (passed|deselected|warning)', summary):
            totals[word] += int(count)
        seconds += Decimal(re.search(r' in ([0-9]+\.[0-9]{2})s', summary)[1])
    clauses = [f"{totals['passed']} passed"]
    if totals['deselected']:
        clauses.append(f"{totals['deselected']} deselected")
    if totals['warning']:
        clauses.append(f"{totals['warning']} warning{'' if totals['warning'] == 1 else 's'}")
    line = f"{', '.join(clauses)} in {seconds:.2f}s"
    require(SUMMARY.fullmatch(line), f'the {label} sum is not a passing summary')
    return line


def join(path, run_id, attempt, tree, results):
    plan = read_plan(path, run_id, attempt, tree)
    stamp = read_canonical(path + '.started', 'start stamp', ('run_id', 'run_attempt', 'started_at'))
    require((stamp['run_id'], stamp['run_attempt']) == (run_id, attempt), 'start stamp is from another run or attempt')
    require(is_int(stamp['started_at']), 'start stamp is not an integer')
    expected = {f'{index}.json' for index in range(PART_COUNT)}
    try:
        present = set(os.listdir(results))
    except OSError:
        raise Refused('the results directory is unreadable')
    require(not expected - present, f'missing part result {sorted(expected - present)}')
    require(not present - expected, f'repeated or unknown part result {sorted(present - expected)}')
    ids_by_file = {}
    for node_id in plan['collected']:
        ids_by_file.setdefault(file_of(node_id), []).append(node_id)
    ran, finished, summaries = Counter(), [], {'suite_summary': [], 'serial_summary': []}
    for part in plan['parts']:
        index = part['index']
        result = read_canonical(Path(results) / f'{index}.json', f'part {index}', (
            'run_id', 'run_attempt', 'index', 'tree', 'status', 'suite_summary', 'serial_summary',
            'finished_at', 'leak', 'junit'))
        ids = part['cases'] + [node_id for name in part['files'] for node_id in ids_by_file[name]]
        ran += check_result(result, part, run_id, attempt, tree, ids)
        finished.append(result['finished_at'])
        for kind, lines in summaries.items():
            if result[kind] is not None:
                lines.append(result[kind])
    require(ran == Counter(map(pair, plan['collected'])), 'the parts do not cover exactly the collected tests')
    suite = sum_summaries(summaries['suite_summary'], 'suite')
    serial = sum_summaries(summaries['serial_summary'], 'serial')
    seconds = max(finished) - stamp['started_at']
    require(seconds >= 0, 'a part finished before the start stamp')
    print(f'{tree}\n{suite}\n{serial}\nleak=0\nsuite_seconds={seconds}')


try:
    {'plan': write_plan, 'share': write_share, 'result': write_result, 'join': join}[COMMAND](*sys.argv[5:])
except Exception as exc:  # Every unforeseen shape is a refusal, never a pass.
    reason = str(exc) if isinstance(exc, Refused) else f'{COMMAND} check failed: {type(exc).__name__}'
    print('merge-gate: ' + ' '.join(reason.split()), file=sys.stdout if COMMAND == 'join' else sys.stderr)
    sys.exit(1)
PY
}

git worktree add --quiet --detach "$worktree" "$base"
cd -- "$worktree"
for head in "$@"; do
  if ! git -c user.name=Workro -c user.email=workro merge --no-edit "$head"; then
    join_failure="merge-gate: merge failed for head $head"
    if [[ "$mode" != join ]]; then
      printf '%s\n' "$join_failure" >&2
    fi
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

collect() {
  local rc=0
  # -rs reports a module that skips itself; it has no node ids, so it would vanish from the plan.
  "$pytest_python" -m pytest --collect-only -q -rs -p no:cacheprovider --color=no "$@" \
    > "$scratch/collect.log" || rc=$?
  # Exit 5 is an empty collection, which the plan reports when nothing at all was collected.
  if [[ "$rc" -ne 0 && "$rc" -ne 5 ]] || grep -q '^SKIPPED ' "$scratch/collect.log"; then
    cat -- "$scratch/collect.log" >&2
    printf 'merge-gate: test collection failed or skipped a module (exit=%s)\n' "$rc" >&2
    exit 1
  fi
  cat -- "$scratch/collect.log" >> "$scratch/collected"
}

write_result() {
  gate_python result "$results/$part.json" "$run_id" "$run_attempt" "$part" "$tree" "$1" \
    "$suite_summary" "$serial_summary" "$leak_ran" "$leak_rc" "$scratch/suite.xml" "$scratch/serial.xml"
}

if [[ "$mode" == plan ]]; then
  collect tests --ignore=tests/test_workro_run.py
  collect tests/test_workro_run.py
  gate_python plan "$plan" "$run_id" "$run_attempt" "$tree" "$WORKRO_GATE_STARTED_AT" "$scratch/collected"
  exit 0
fi

if [[ "$mode" == part ]]; then
  status=failed
  if gate_python share "$plan" "$run_id" "$run_attempt" "$tree" "$part" "$scratch"; then
    share=()
    while IFS= read -r -d '' item; do share+=("$item"); done < "$scratch/share"
    if [[ -s "$scratch/share" ]]; then
      if [[ -e "$scratch/share-is-serial" ]]; then
        serial_summary="$(run_pytest serial "${share[@]}")" || serial_rc=$?
      else
        suite_summary="$(run_pytest suite -n auto --dist loadfile "${share[@]}")" || suite_rc=$?
      fi
    fi
    if [[ -e "$scratch/share-has-leak" ]]; then
      python3 -I -B scripts/leak_scan.py || leak_rc=$?
      leak_ran=1
    fi
    if (( suite_rc == 0 && serial_rc == 0 && leak_rc == 0 )); then
      status=passed
    fi
  fi
  write_result "$status"
  rmdir -- "$claim"
  [[ "$status" == passed ]]
  exit
fi

if [[ "$mode" == join ]]; then
  join_rc=0
  gate_python join "$plan" "$run_id" "$run_attempt" "$tree" "$results" > "$scratch/verdict" || join_rc=$?
  if [[ "$join_rc" -ne 0 ]]; then
    if [[ -s "$scratch/verdict" ]]; then
      join_failure="$(< "$scratch/verdict")"
    fi
    exit "$join_rc"
  fi
  publish_record < "$scratch/verdict"
  exit 0
fi

SECONDS=0
suite_summary="$(run_pytest suite -n auto --dist loadfile tests --ignore=tests/test_workro_run.py)" || suite_rc=$?
serial_summary="$(run_pytest serial tests/test_workro_run.py)" || serial_rc=$?
python3 -I -B scripts/leak_scan.py || leak_rc=$?
suite_seconds="$SECONDS"

printf '%s\n%s\n%s\nleak=%d\nsuite_seconds=%d\n' \
  "$tree" "$suite_summary" "$serial_summary" "$leak_rc" "$suite_seconds" > "$scratch/verdict"
publish_record < "$scratch/verdict"

(( suite_rc == 0 && serial_rc == 0 && leak_rc == 0 ))
