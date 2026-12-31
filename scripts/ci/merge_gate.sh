#!/usr/bin/env bash
set -euo pipefail

# With WORKRO_GATE_MODE unset this is the one-machine gate. The hosted fan-out sets it to
# indexes, plan, part, or join. WORKRO_GATE_PART_COUNT overrides the default of 8 parts
# (1 for single-part CI selections, or >= 3 for fan-out).
PART_COUNT=8
# A line "# weight <path> <seconds>" holds the measured seconds of a heavy whole file (5 seconds
# or more). Any other whole file uses a calibrated per-case estimate (ceil(cases * 0.25s)).
# A line "# weight <node-id> <seconds>" holds the measured time of one case of the two files that
# are planned by case. The lines may be old: a missing case gets a middle weight and an unknown
# name is ignored.
# gate-weights: start
# weight tests/test_s9_vm_writer_e2e.py 191
# weight tests/test_red_verify_rework.py 185
# weight tests/test_s9_rework_family.py 183
# weight tests/test_early_ci.py 183
# weight tests/test_keyless_entry.py 165
# weight tests/test_w4_regate.py 157
# weight tests/test_s9_review_leg_deadline.py 147
# weight tests/test_s9_g1_push.py 118
# weight tests/test_s9_slot_hold.py 116
# weight tests/test_ci_macos_scope.py 105
# weight tests/test_workro_run_intake.py 104
# weight tests/test_s9_peer_writer.py 100
# weight tests/test_entry_sweep.py 99
# weight tests/test_ci_select.py 95
# weight tests/test_remote_dispatch.py 94
# weight tests/test_rework_claude_first.py 93
# weight tests/test_merge_gate.py 79
# weight tests/test_s1a_run_lock.py 77
# weight tests/test_s358_data_level.py 76
# weight tests/test_automerge.py 67
# weight tests/test_cloud_review_delivery.py 65
# weight tests/test_vendor_legacy_smoke.py 59
# weight tests/test_accept_remote_guard.py 57
# weight tests/test_vm_writer_identity.py 57
# weight tests/test_s9_agy_cloud_ask.py 56
# weight tests/test_s9_rework_writer_fallback.py 55
# weight tests/test_rework_seat_wait.py 55
# weight tests/test_cursor_refusal.py 53
# weight tests/test_s9_intake_split.py 50
# weight tests/test_workro_run_datalevel.py 50
# weight tests/test_cli.py 47
# weight tests/test_ops_scripts.py 44
# weight tests/test_capacity_cli.py 36
# weight tests/test_i593_w9_live_board_ctl.py 30
# weight tests/test_preflight_gate.py 27
# weight tests/test_ship.py 20
# weight tests/test_s1b_bot_repo.py 18
# weight tests/test_dispatch.py 16
# weight tests/test_boundary.py 15
# weight tests/test_exec_local.py 15
# weight tests/test_accept.py 13
# weight tests/test_s2_entry_ship.py 11
# weight tests/test_vm_adapter.py 11
# weight tests/test_s9_host_occupancy.py 10
# weight tests/test_plan_check.py 9
# weight tests/test_scheduler.py 7
# weight tests/test_s1b_go.py::GoEndToEndTests::test_engine_pin_kill_resume_refusals_and_old_journals 76
# weight tests/test_s1b_go.py::GoEndToEndTests::test_gowave_fanout_fanin 74
# weight tests/test_s1b_go.py::GoEndToEndTests::test_gowave_three_waves_risk_checkout_and_no_deps 66
# weight tests/test_s1b_go.py::GoEndToEndTests::test_kills_refusals_hard_deps_and_disabled_repo 63
# weight tests/test_s1b_go.py::GoDeployCheckoutTests::test_base_sha_not_called_when_deploy_is_not_ok 55
# weight tests/test_s1b_go.py::GoEndToEndTests::test_gowave_crash_recovery_base_and_old_journals 49
# weight tests/test_s1b_go.py::GoEndToEndTests::test_engine_pin_pointer_move_waves_ship_and_same_wave_overlap 45
# weight tests/test_s1b_go.py::GoEndToEndTests::test_e2e_sentence_to_deploy_by_hand_no_automerge 45
# weight tests/test_s1b_go.py::GoEndToEndTests::test_go_ships_deferred_wave_in_one_call 43
# weight tests/test_s1b_go.py::GoEndToEndTests::test_split_risk_floor_and_model_upgrade 41
# weight tests/test_s1b_go.py::GoEndToEndTests::test_old_drive_before_wave_two_uses_a_fresh_ledger 40
# weight tests/test_s1b_go.py::GoEndToEndTests::test_go_ships_two_prs_in_one_call 30
# weight tests/test_s1b_go.py::GoEndToEndTests::test_two_runs_wait_for_the_lock_and_merge_in_turn 30
# weight tests/test_s1b_go.py::GoDeployCheckoutTests::test_ok_deploy_imports_merged_commit_for_the_next_start 28
# weight tests/test_s1b_go.py::GoEndToEndTests::test_drive_timeout_and_writer_budget_cutoff_reasons 26
# weight tests/test_s1b_go.py::GoDeployCheckoutTests::test_base_sha_refusal_still_ends_ok 26
# weight tests/test_s1b_go.py::GoEndToEndTests::test_engine_pin_two_concurrent_go_runs 24
# weight tests/test_s1b_go.py::GoEndToEndTests::test_ship_signature_poll_and_kill_resume_end_to_end 23
# weight tests/test_s1b_go.py::GoEndToEndTests::test_bare_env_split_copy_no_pycache_and_ship_resume 22
# weight tests/test_s1b_go.py::GoEndToEndTests::test_go_in_progress_ci_does_not_sleep 20
# weight tests/test_s1b_go.py::GoEndToEndTests::test_go_resumes_ship_after_kill_at_drive_write 19
# weight tests/test_s1b_go.py::GoEndToEndTests::test_old_drive_with_only_child_record_takes_pointer_after_pr 17
# weight tests/test_s1b_go.py::GoOrderPassTests::test_d_goal_bytes_reach_the_task_file_the_writer_and_the_reviewer 16
# weight tests/test_s1b_go.py::GoEndToEndTests::test_bare_env_handoff_refusals_and_sentinel 3
# weight tests/test_s1b_go.py::GoEndToEndTests::test_bare_env_resume_symlink_and_pythonpath_precedence 2
# weight tests/test_s1b_go.py::GoEndToEndTests::test_handoff_relative_state_directory 2
# weight tests/test_s1b_go.py::GoEndToEndTests::test_goal_write_failure_returns_go_result 1
# weight tests/test_workro_run.py::ChinesePrBodyTests::test_exact_body_bytes_and_leading_dash_on_remote_and_local_paths 24
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_real_e2e_resume_already_submitted_and_resumable_next_command 21
# weight tests/test_workro_run.py::WorkroRunRealEndToEndBatchTests::test_batch_opens_prs_each_and_in_dependency_order 12
# weight tests/test_workro_run.py::WorkroRunDriverTests::test_concurrent_accept_policies_survive_an_aborted_run 11
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_slow_rework_writer_pauses_the_coordination_clock 10
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_high_risk_rework_runs_every_review_role_for_the_new_tip 10
# weight tests/test_workro_run.py::ChinesePrBodyTests::test_local_open_gets_only_the_body_flags_that_were_given 10
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_second_block_escalates_writer_and_rebinds_review 9
# weight tests/test_workro_run.py::WorkroRunDriverTests::test_hand_ci_wait_polls_until_limit_with_and_without_no_auto_merge 9
# weight tests/test_workro_run.py::WorkroRunDriverRemoteAndPreflightTests::test_remote_writer_stops_before_opening_pr 8
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_rework_stops_after_third_verdict 8
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_high_risk_retries_one_malformed_verdict_with_three_distinct_passing_reviewers 8
# weight tests/test_workro_run.py::WorkroRunRealEndToEndPlacementTests::test_implement_placement_cli_overrides_writer_ranking_without_modifying_global_config 8
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_real_e2e_remote_open_pr_blocks_on_non_go_verdict_and_nonzero_writer_exit 8
# weight tests/test_workro_run.py::ChinesePrBodyTests::test_explicit_body_is_the_whole_remote_body 8
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_hung_rework_writer_hits_writer_expiry_and_reaps_the_wait_group 7
# weight tests/test_workro_run.py::WorkroRunRealEndToEndBatchTests::test_file_edge_uses_accepted_parent_tip 7
# weight tests/test_workro_run.py::WorkroRunRealEndToEndBatchTests::test_interface_edge_uses_accepted_parent_tip 7
# weight tests/test_workro_run.py::WorkroRunRealEndToEndBatchTests::test_batch_cloud_cap_spills_peer_to_local 7
# weight tests/test_workro_run.py::WorkroRunRealEndToEndPlacementTests::test_implement_placement_rejects_illegal_lanes_and_local_only_data_level 7
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_rework_opens_latest_reviewed_branch 6
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_rework_dispatch_receives_the_pinned_run_policy 6
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_high_risk_accepts_a_clean_patch_with_only_speculative_notes 6
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_f4_high_risk_remote_driver_opens_after_three_role_reviews 6
# weight tests/test_workro_run.py::ChinesePrBodyTests::test_high_risk_body_lists_the_three_roles_in_order 6
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_rework_after_pre_submit_failure_and_successful_fallback 6
# weight tests/test_workro_run.py::WorkroRunRealEndToEndReworkTests::test_second_valid_block_on_codex_stops_before_third_writer 6
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_accept_rejection_retry_gets_fresh_review 6
# weight tests/test_workro_run.py::WorkroRunDriverFlowTests::test_batch_waiter_stops_on_no_legal_candidate_even_with_local_capacity_and_retries_backpressure 6
# weight tests/test_workro_run.py::WorkroRunDriverTests::test_live_planner_persists_manifest_node_map 6
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_stop_loss_starts_at_joined_verdicts_after_reviewer_skew 6
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_non_split_high_risk_drives_three_reviews_and_gates_open_pr 5
# weight tests/test_workro_run.py::WorkroRunRealEndToEndBatchTests::test_batch_writers_overlap_on_the_same_plane_under_cap 5
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_failed_remote_rework_writer_and_stale_paused_state_resume_coordination_clock 5
# weight tests/test_workro_run.py::WorkroRunRealEndToEndPlacementTests::test_task_spec_placement_constraint_batch_and_invalid_spec_refusal 5
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_malformed_verdict_gets_one_retry_without_another_writer 4
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_failed_rework_writer_resumes_coordination_clock_on_exit_and_retry 4
# weight tests/test_workro_run.py::WorkroRunRealEndToEndPlacementTests::test_default_task_file_run_id_is_lowercase 4
# weight tests/test_workro_run.py::WorkroRunDriverTests::test_intake_unlisted_companion_test_is_advisory_and_outside_ref_still_refuses 4
# weight tests/test_workro_run.py::WorkroRunDriverReviewTests::test_empty_verdict_twice_stops_for_human_review 4
# weight tests/test_workro_run.py::WorkroRunRealEndToEndTests::test_real_e2e_remote_writer_collect_local_review_acceptances_and_pr 4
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

parse_part_count() {
  if [[ -n "${WORKRO_GATE_PART_COUNT+set}" ]]; then
    if [[ ! "$WORKRO_GATE_PART_COUNT" =~ ^(1|[3-9]|[1-9][0-9]{1,3})$ ]]; then
      refuse_input "WORKRO_GATE_PART_COUNT must be 1 or an integer >= 3"
    fi
    PART_COUNT="$WORKRO_GATE_PART_COUNT"
  fi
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
  parse_part_count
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

parse_part_count

checkout_mode=0
if [[ -n "${WORKRO_GATE_CHECKOUT+set}" ]]; then
  case "$WORKRO_GATE_CHECKOUT" in
    0|1) checkout_mode="$WORKRO_GATE_CHECKOUT" ;;
    *) refuse_input "WORKRO_GATE_CHECKOUT must be 0 or 1" ;;
  esac
fi

docs_only=0
if [[ -n "${WORKRO_GATE_DOCS_ONLY+set}" ]]; then
  case "$WORKRO_GATE_DOCS_ONLY" in
    0|1) docs_only="$WORKRO_GATE_DOCS_ONLY" ;;
    *) refuse_input "WORKRO_GATE_DOCS_ONLY must be 0 or 1" ;;
  esac
fi

py_version=""
if [[ -n "${WORKRO_GATE_PYTHON_VERSION+set}" ]]; then
  if [[ ! "$WORKRO_GATE_PYTHON_VERSION" =~ ^[0-9]+\.[0-9]+$ ]]; then
    refuse_input "WORKRO_GATE_PYTHON_VERSION is not a major.minor version"
  fi
  py_version="$WORKRO_GATE_PYTHON_VERSION"
fi

selection=""
if [[ -n "${WORKRO_GATE_SELECTION+set}" ]]; then
  [[ -n "$WORKRO_GATE_SELECTION" ]] || refuse_input "WORKRO_GATE_SELECTION is empty"
  [[ "$mode" == plan ]] || refuse_input "WORKRO_GATE_SELECTION is only valid in plan mode"
  selection="$(absolute "$WORKRO_GATE_SELECTION")"
fi

if [[ "$checkout_mode" == 1 && -z "$mode" ]]; then
  refuse_input "WORKRO_GATE_CHECKOUT requires WORKRO_GATE_MODE"
fi
if [[ "$docs_only" == 1 && -z "$mode" ]]; then
  refuse_input "WORKRO_GATE_DOCS_ONLY requires WORKRO_GATE_MODE"
fi
if [[ "$docs_only" == 1 && -n "$selection" ]]; then
  refuse_input "WORKRO_GATE_DOCS_ONLY cannot be combined with WORKRO_GATE_SELECTION"
fi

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
  plan_attempt="$run_attempt"
  if [[ -n "${WORKRO_GATE_PLAN_ATTEMPT+set}" ]]; then
    plan_attempt="$WORKRO_GATE_PLAN_ATTEMPT"
    [[ "$plan_attempt" =~ ^[1-9][0-9]*$ ]] || refuse_input "WORKRO_GATE_PLAN_ATTEMPT is not a run attempt"
    if (( plan_attempt > run_attempt )); then
      refuse_input "WORKRO_GATE_PLAN_ATTEMPT exceeds WORKRO_GATE_RUN_ATTEMPT"
    fi
    if [[ "$mode" == plan && "$plan_attempt" != "$run_attempt" ]]; then
      refuse_input "WORKRO_GATE_PLAN_ATTEMPT must match WORKRO_GATE_RUN_ATTEMPT in plan mode"
    fi
  fi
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

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=user.useConfigOnly GIT_CONFIG_VALUE_0=true
unset EMAIL GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL

if [[ "$checkout_mode" == 1 ]]; then
  if [[ $# -ne 0 ]]; then
    refuse_input "WORKRO_GATE_CHECKOUT takes no commit arguments"
  fi
  git rev-parse -q --verify 'HEAD^{commit}' >/dev/null 2>&1 || refuse_input "HEAD is not an available commit"
else
  if [[ $# -lt 2 ]]; then
    join_failure="merge-gate: expected a base SHA and at least one head SHA"
    printf 'Usage: %s <base_sha> <head_sha>...\n' "$0" >&2
    exit 2
  fi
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
fi

repo="$(git rev-parse --show-toplevel)"
scratch="$(mktemp -d)"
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
  python3 -I -B - "$script" "$PART_COUNT" "$checkout_mode" "$docs_only" "$py_version" "$@" <<'PY'
from collections import Counter
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

SCRIPT = sys.argv[1]
PART_COUNT = int(sys.argv[2])
CHECKOUT_MODE = sys.argv[3] == '1'
DOCS_ONLY = sys.argv[4] == '1'
PY_VERSION = sys.argv[5] or None
COMMAND = sys.argv[6]
LEAK_INDEX = 0 if PART_COUNT == 1 else 2
SERIAL_FILE = 'tests/test_workro_run.py'
SPLIT_FILE = 'tests/test_s1b_go.py'
# Heavy stateless suites (>= 116s) split by case across multi-part runs so one
# file does not sit as a 116-191s brick on one xdist worker under --dist loadfile.
# tests/test_w4_regate.py is intentionally excluded (setUpClass fixture, pinned whole).
HEAVY_SPLIT_FILES = frozenset({
    'tests/test_s9_vm_writer_e2e.py',
    'tests/test_red_verify_rework.py',
    'tests/test_s9_rework_family.py',
    'tests/test_early_ci.py',
    'tests/test_keyless_entry.py',
    'tests/test_s9_review_leg_deadline.py',
    'tests/test_s9_g1_push.py',
    'tests/test_s9_slot_hold.py',
})
# Seconds of a case that the weight table does not know.
MIDDLE_SECONDS = {SPLIT_FILE: 30, SERIAL_FILE: 5}
# Calibrated fallback seconds per test case for unweighted whole/partial files.
DEFAULT_CASE_SECONDS = 0.25
# The class fixture of this whole file keeps one worker busy for this long.
FIXTURE_FILE = 'tests/test_w4_regate.py'
FIXTURE_SECONDS = 150


def active_heavy_splits(file_counts):
    if PART_COUNT <= 1:
        return set()
    return {path for path in HEAVY_SPLIT_FILES if file_counts.get(path, 0) >= 2}


def file_seconds(path, count, weights):
    return weights.get(path, max(1, math.ceil(count * DEFAULT_CASE_SECONDS)))
TREE = re.compile(r'[0-9a-f]{40}')
DURATION = r' in [0-9]+\.[0-9]{2}s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?'
# The final record must match GATE_SUMMARY in src/workro/ship.py. Individual
# pytest reports can also contain expected failures and non-strict XPASSes.
SUMMARY = re.compile(r'[1-9][0-9]* passed(?:, [1-9][0-9]* (?:deselected|warnings?))*' + DURATION)
PART_SUMMARY = re.compile(r'[1-9][0-9]* (?:passed|xfailed|xpassed)'
                          r'(?:, [1-9][0-9]* (?:deselected|xfailed|xpassed|warnings?))*' + DURATION)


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
    # pytest's JUnit writer keeps the entire parameter suffix in the case name.
    address, bracket, params = node_id.partition('[')
    pieces = address.split('::')
    require(len(pieces) >= 2 and all(pieces) and pieces[0].endswith('.py'), f'unreadable node id {node_id!r}')
    return '.'.join([pieces[0][:-3].replace('/', '.'), *pieces[1:-1]]), pieces[-1] + bracket + params


def file_of(node_id):
    return node_id.split('::')[0]


def plan_fields():
    fields = ['tree', 'run_id', 'run_attempt', 'part_count', 'files', 'collected', 'parts']
    if CHECKOUT_MODE or DOCS_ONLY or PY_VERSION is not None:
        fields += ['docs_only', 'partial_files', 'python_version']
    return tuple(fields)


def result_fields():
    fields = [
        'run_id', 'run_attempt', 'index', 'tree', 'status', 'suite_summary', 'serial_summary',
        'finished_at', 'leak', 'junit',
    ]
    if PY_VERSION is not None:
        fields.append('python_version')
    return tuple(fields)


def read_weights():
    lines = Path(SCRIPT).read_text(encoding='utf-8').splitlines()
    start, end = '# gate-weights: start', '# gate-weights: end'
    require(lines.count(start) == lines.count(end) == 1 and lines.index(start) < lines.index(end),
            'the weight table markers are unreadable')
    weights = {}
    for line in lines[lines.index(start) + 1:lines.index(end)]:
        match = re.fullmatch(r'# weight (tests/\S+\.py(?:::\S+)?) ([1-9][0-9]*)', line)
        # Exactly the files that are planned by case have their weights by case.
        require(match and ('::' in match[1]) == (file_of(match[1]) in MIDDLE_SECONDS) and match[1] not in weights,
                f'bad weight line {line!r}')
        weights[match[1]] = int(match[2])
    return weights


def parse_selection(selection_path, scratch):
    sel = Path(selection_path)
    require(sel.is_file(), f'CI FAIL: missing PR test list: {selection_path}')
    try:
        raw = sel.read_bytes()
    except OSError:
        raise Refused(f'CI FAIL: missing PR test list: {selection_path}')
    require(bool(raw), 'CI FAIL: no PR tests selected')
    require(raw.endswith(b'\0'), 'CI FAIL: unterminated target record in PR test list')
    root = Path(os.path.realpath('.'))
    seen = set()
    unique = []
    for chunk in raw[:-1].split(b'\0'):
        require(bool(chunk), 'CI FAIL: empty target record in PR test list')
        try:
            item = chunk.decode('utf-8')
        except UnicodeDecodeError:
            raise Refused('CI FAIL: invalid Linux target record')
        require(
            not item.startswith('-') and '\n' not in item and '\r' not in item and '\\' not in item,
            f'CI FAIL: invalid Linux target record: {item}',
        )
        file_part = file_of(item)
        path = Path(file_part)
        require(
            bool(file_part) and file_part.endswith('.py')
            and not path.is_absolute() and '..' not in path.parts and '.' not in path.parts
            and path.as_posix() == file_part and path.parts[0] == 'tests',
            f'CI FAIL: invalid Linux target record: {item}',
        )
        require(Path(os.path.realpath(path)).is_relative_to(root),
                f'CI FAIL: invalid Linux target record: {item}')
        if '::' in item:
            require(all(item.partition('[')[0].split('::')), f'CI FAIL: invalid Linux target record: {item}')
        if item not in seen:
            seen.add(item)
            unique.append(item)
    require(bool(unique), 'CI FAIL: no PR tests selected')
    whole_files = {item for item in unique if '::' not in item}
    effective = [item for item in unique if '::' not in item or file_of(item) not in whole_files]
    suite_targets = [item for item in effective if file_of(item) != SERIAL_FILE]
    serial_targets = [item for item in effective if file_of(item) == SERIAL_FILE]
    scratch = Path(scratch)
    (scratch / 'select-suite').write_bytes(b''.join(t.encode('utf-8') + b'\0' for t in suite_targets))
    (scratch / 'select-serial').write_bytes(b''.join(t.encode('utf-8') + b'\0' for t in serial_targets))
    # Collect a whole module once, but retain overlapping fixed selectors for
    # validation. Passing both to pytest can suppress other cases in the module.
    (scratch / 'requested').write_text(canonical(unique), encoding='utf-8')


def deal_cases(cases, weights, load, parts):
    """Give each case, longest first, to the part with the least seconds."""
    timed = [(weights.get(node_id, MIDDLE_SECONDS[file_of(node_id)]), node_id) for node_id in cases]
    for seconds, node_id in sorted(timed, key=lambda item: (-item[0], item[1])):
        index = min(load, key=lambda item: (load[item], item))
        parts[index]['cases'].append(node_id)
        load[index] += seconds


def pack(collected, weights, partial_files=()):
    parts = [{'index': index, 'files': [], 'cases': [], 'leak': index == LEAK_INDEX} for index in range(PART_COUNT)]
    counts = Counter(file_of(node_id) for node_id in collected)
    partial_set = set(partial_files)
    partial_by_file = {}
    for node_id in collected:
        path = file_of(node_id)
        if path in partial_set:
            partial_by_file.setdefault(path, []).append(node_id)
    split_cases = [node_id for node_id in collected if file_of(node_id) == SPLIT_FILE]
    serial_cases = [node_id for node_id in collected if file_of(node_id) == SERIAL_FILE]
    # One worker of a part runs all its split cases in turn, and its serial cases
    # run alone after them, so balance the seconds of both together. Then place the
    # remaining whole files, partial selections, and heavy split-file cases against
    # the unified total load so no shard accumulates heavy bricks or skewed load.
    long_load = dict.fromkeys(range(PART_COUNT), 0)
    heavy_splits = active_heavy_splits(counts) - partial_set
    placed = {SERIAL_FILE, SPLIT_FILE} | heavy_splits | partial_set
    fixture_placed = bool(split_cases and FIXTURE_FILE in counts)
    if fixture_placed:
        # Selecting methods still runs their class fixture. Keep those selectors
        # together on the part of the leak scan without expanding them to the whole file.
        if FIXTURE_FILE in partial_by_file:
            parts[LEAK_INDEX]['cases'].extend(partial_by_file.pop(FIXTURE_FILE))
        else:
            parts[LEAK_INDEX]['files'].append(FIXTURE_FILE)
        long_load[LEAK_INDEX] = FIXTURE_SECONDS
        placed.add(FIXTURE_FILE)
    deal_cases(split_cases, weights, long_load, parts)
    deal_cases(serial_cases, weights, long_load, parts)
    total_load = dict(long_load)
    if fixture_placed:
        # long_load[LEAK_INDEX] already reserved FIXTURE_SECONDS for the class fixture;
        # only add any whole-file weight above that floor so it is not double-counted.
        fixture_cost = max(FIXTURE_SECONDS, file_seconds(FIXTURE_FILE, counts[FIXTURE_FILE], weights))
        total_load[LEAK_INDEX] += fixture_cost - FIXTURE_SECONDS
    items = [(file_seconds(path, count, weights), count, 0, path, None) for path, count in counts.items() if path not in placed]
    items += [(max(1, math.ceil(len(cases) * DEFAULT_CASE_SECONDS)), len(cases), 1, path, cases) for path, cases in partial_by_file.items()]
    if heavy_splits:
        heavy_by_file = {}
        for node_id in collected:
            path = file_of(node_id)
            if path in heavy_splits:
                heavy_by_file.setdefault(path, []).append(node_id)
        for path, cases in sorted(heavy_by_file.items()):
            case_cost = file_seconds(path, counts[path], weights) / len(cases)
            for node_id in cases:
                items.append((case_cost, 1, 2, node_id, path))
    per_file_load = {}
    for cost, count, kind, name, extra in sorted(items, key=lambda item: (-item[0], -item[1], item[2], item[3])):
        # Balance combined long-case and file seconds across parts; on a tie prefer
        # fewer cases of the same split file (then fewer long seconds) so cases spread.
        if kind == 2:
            pf = per_file_load.setdefault(extra, dict.fromkeys(range(PART_COUNT), 0))
            index = min(total_load, key=lambda item: (total_load[item], pf[item], long_load[item], item))
            parts[index]['cases'].append(name)
            pf[index] += 1
        else:
            index = min(total_load, key=lambda item: (total_load[item], long_load[item], item))
            if kind == 0:
                parts[index]['files'].append(name)
            else:
                parts[index]['cases'].extend(extra)
        total_load[index] += cost
    for part in parts:
        part['files'].sort()
        part['cases'].sort()
    return dict(counts), parts


def check_plan(plan):
    require(type(plan['tree']) is str and TREE.fullmatch(plan['tree']), 'plan tree is unreadable')
    require(is_int(plan['part_count']) and plan['part_count'] == PART_COUNT, 'plan part count is wrong')
    plan_docs_only = plan.get('docs_only', False)
    require(type(plan_docs_only) is bool and plan_docs_only is DOCS_ONLY, 'plan docs-only mode mismatch')
    if 'python_version' in plan:
        require(plan['python_version'] == PY_VERSION, 'plan Python version mismatch')
    partial_files = plan.get('partial_files', [])
    require(is_strings(partial_files) and partial_files == sorted(set(partial_files)),
            'plan partial files are unreadable')
    if not CHECKOUT_MODE:
        require(not partial_files, 'merge-gate plan cannot have partial files')
    partial_set = set(partial_files)
    require(partial_set.isdisjoint({SERIAL_FILE, SPLIT_FILE}), 'plan partial files contain reserved path')
    collected, files, parts = plan['collected'], plan['files'], plan['parts']
    require(type(files) is dict and all(map(is_int, files.values())), 'plan files are unreadable')
    require(type(parts) is list and len(parts) == PART_COUNT, 'plan part list is incomplete')
    if DOCS_ONLY:
        require(PART_COUNT == 1, 'docs-only plan must have one leak scan part')
        require(collected == [] and files == {} and not partial_files, 'docs-only plan must be empty')
    else:
        require(is_strings(collected) and collected, 'plan collected no tests')
        require(collected == sorted(set(collected)), 'plan node ids are repeated or unsorted')
        require(max(Counter(map(pair, collected)).values()) == 1, 'plan node ids share a JUnit identity')
        require(files == Counter(map(file_of, collected)), 'plan files do not match its node ids')
        require(partial_set <= set(files), 'plan partial files missing from collected tests')
    case_file_set = {SERIAL_FILE, SPLIT_FILE} | active_heavy_splits(files) | partial_set
    planned_files, planned_cases = [], []
    for index, part in enumerate(parts):
        require(type(part) is dict and set(part) == {'index', 'files', 'cases', 'leak'}
                and is_int(part['index']) and part['index'] == index
                and is_strings(part['files']) and is_strings(part['cases']), f'plan part {index} is unreadable')
        require(part['files'] == sorted(part['files']) and part['cases'] == sorted(part['cases']),
                f'plan part {index} is unsorted')
        require(part['leak'] is (index == LEAK_INDEX), f'plan part {index} has the wrong leak flag')
        if CHECKOUT_MODE and not DOCS_ONLY:
            require(part['files'] or part['cases'], f'plan part {index} has no assigned tests')
        require(case_file_set.isdisjoint(part['files']), f'plan part {index} has a forbidden file')
        require(all(file_of(nid) in case_file_set for nid in part['cases']),
                f'plan part {index} has the wrong kind')
        planned_files += part['files']
        planned_cases += part['cases']
    if DOCS_ONLY:
        require(not planned_files and not planned_cases, 'docs-only plan must have empty parts')
        return
    whole_expected = sorted(set(files) - case_file_set)
    require(sorted(planned_files) == whole_expected, 'plan files are not a partition')
    case_expected = [node_id for node_id in collected if file_of(node_id) in case_file_set]
    require(sorted(planned_cases) == case_expected, 'plan cases are not a partition')
    split_ids = [node_id for node_id in collected if file_of(node_id) == SPLIT_FILE]
    if len(split_ids) >= 2 and PART_COUNT > 1:
        split_parts = sum(
            1 for part in parts
            if any(file_of(nid) == SPLIT_FILE for nid in part['cases'])
        )
        require(split_parts >= 2, 'split file is not spread across more than one part')


def read_plan(path, run_id, attempt, tree):
    plan = read_canonical(path, 'plan', plan_fields())
    require((plan['run_id'], plan['run_attempt']) == (run_id, attempt), 'plan is from another run or attempt')
    require(plan['tree'] == tree, 'merged tree differs from the plan tree')
    check_plan(plan)
    return plan


def matches_target(node_id, target):
    # pytest also accepts a class or an unparametrized function as a target.
    address = node_id.partition('[')[0]
    return node_id == target or address == target or address.startswith(target + '::')


def write_plan(path, run_id, attempt, tree, started_at, scratch):
    scratch = Path(scratch)
    collected = sorted(set((scratch / 'collected').read_text(encoding='utf-8').splitlines()))
    requested = json.loads((scratch / 'requested').read_text(encoding='utf-8'))
    for target in requested:
        if '::' in target:
            require(any(matches_target(nid, target) for nid in collected),
                    f'CI FAIL: invalid Linux target record: {target}')
    partial_files = sorted(set(map(file_of, requested)) - set(requested) - {SERIAL_FILE, SPLIT_FILE})
    files, parts = pack(collected, read_weights(), partial_files)
    plan = {'tree': tree, 'run_id': run_id, 'run_attempt': attempt, 'part_count': PART_COUNT,
            'files': files, 'collected': collected, 'parts': parts}
    if CHECKOUT_MODE or DOCS_ONLY or PY_VERSION is not None:
        plan['docs_only'] = DOCS_ONLY
        plan['partial_files'] = partial_files
        plan['python_version'] = PY_VERSION
    check_plan(plan)
    write_atomic(path + '.started', {'run_id': run_id, 'run_attempt': attempt, 'started_at': int(started_at)})
    write_atomic(path, plan)


def write_share(path, run_id, attempt, tree, index, scratch):
    plan = read_plan(path, run_id, attempt, tree)
    part = plan['parts'][int(index)]
    scratch = Path(scratch)
    suite_items = list(part['files']) + [nid for nid in part['cases'] if file_of(nid) != SERIAL_FILE]
    serial_items = [nid for nid in part['cases'] if file_of(nid) == SERIAL_FILE]
    # pytest starts the files in this order: single cases first, then the slowest whole file.
    weights = read_weights()
    suite_items.sort(
        key=lambda item: (0, 0, 0)
        if '::' in item
        else (1, -file_seconds(item, plan['files'][item], weights), -plan['files'][item])
    )
    (scratch / 'share-suite').write_bytes(b''.join(item.encode() + b'\0' for item in suite_items))
    (scratch / 'share-serial').write_bytes(b''.join(item.encode() + b'\0' for item in serial_items))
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
    payload = {
        'run_id': run_id, 'run_attempt': attempt, 'index': int(index), 'tree': tree, 'status': status,
        'suite_summary': suite or None, 'serial_summary': serial or None, 'finished_at': int(time.time()),
        'leak': leak, 'junit': junit,
    }
    if PY_VERSION is not None:
        payload['python_version'] = PY_VERSION
    write_atomic(path, payload)


FLAT_RESULT = re.compile(r'^(0|[1-9][0-9]*)\.json$')
ARTIFACT_DIR = re.compile(
    r'^(?:ci-part-py([0-9]+\.[0-9]+)|merge-gate-part)-([1-9][0-9]*)-(0|[1-9][0-9]*)$'
)
ATTEMPT_RE = re.compile(r'^[1-9][0-9]*$')


def check_result(result, part, run_id, min_attempt, max_attempt, tree, ids):
    index = part['index']
    label = f'part {index}'
    require(
        result['run_id'] == run_id
        and type(result['run_attempt']) is str
        and ATTEMPT_RE.fullmatch(result['run_attempt']) is not None
        and min_attempt <= int(result['run_attempt']) <= max_attempt,
        f'{label} is from another run or attempt',
    )
    if PY_VERSION is not None:
        require(result['python_version'] == PY_VERSION, f'{label} ran another Python version')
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
    suite_ids = [nid for nid in ids if file_of(nid) != SERIAL_FILE]
    serial_ids = [nid for nid in ids if file_of(nid) == SERIAL_FILE]
    for key, expected_ids in (('suite_summary', suite_ids), ('serial_summary', serial_ids)):
        if expected_ids:
            summary = result[key]
            require(type(summary) is str and PART_SUMMARY.fullmatch(summary), f'{label} has no passing summary')
            require(passing_count(summary) == len(expected_ids), f'{label} summary count differs from its assignment')
        else:
            reason = f'{label} has a summary for an empty share' if not ids else f'{label} has an unexpected summary'
            require(result[key] is None, reason)
    return ran


def load_part_results(results_dir, run_id, min_attempt, max_attempt):
    try:
        entries = sorted(os.listdir(results_dir))
    except OSError:
        raise Refused('the results directory is unreadable')
    root = Path(results_dir)
    # index -> {attempt_int: ('flat', result_dict) | ('dir', dir_path, entry_name)}
    candidates = {}
    unknown = []
    for entry in entries:
        full = root / entry
        flat_match = FLAT_RESULT.fullmatch(entry)
        if flat_match and not full.is_symlink() and full.is_file():
            idx = int(flat_match.group(1))
            if idx >= PART_COUNT:
                unknown.append(entry)
                continue
            result = read_canonical(full, f'part {idx}', result_fields())
            require(
                result['run_id'] == run_id
                and type(result['run_attempt']) is str
                and ATTEMPT_RE.fullmatch(result['run_attempt']) is not None
                and min_attempt <= int(result['run_attempt']) <= max_attempt,
                f'part {idx} is from another run or attempt',
            )
            att = int(result['run_attempt'])
            per_idx = candidates.setdefault(idx, {})
            if att in per_idx:
                raise Refused(f'repeated or unknown part result [{entry!r}]')
            per_idx[att] = ('flat', result)
            continue

        dir_match = ARTIFACT_DIR.fullmatch(entry)
        if dir_match and not full.is_symlink() and full.is_dir():
            dir_py, dir_attempt_str, dir_idx_str = dir_match.groups()
            dir_attempt = int(dir_attempt_str)
            dir_idx = int(dir_idx_str)
            if dir_idx >= PART_COUNT or dir_py != PY_VERSION:
                unknown.append(entry)
                continue
            if dir_attempt < min_attempt or dir_attempt > max_attempt:
                continue
            per_idx = candidates.setdefault(dir_idx, {})
            if dir_attempt in per_idx:
                raise Refused(f'repeated or unknown part result [{entry!r}]')
            per_idx[dir_attempt] = ('dir', full, entry)
            continue

        unknown.append(entry)

    require(not unknown, f'repeated or unknown part result {sorted(unknown)}')
    missing = [f'{index}.json' for index in range(PART_COUNT) if index not in candidates]
    require(not missing, f'missing part result {missing}')

    chosen = {}
    for index in range(PART_COUNT):
        best_attempt = max(candidates[index])
        record = candidates[index][best_attempt]
        if record[0] == 'flat':
            chosen[index] = record[1]
            continue
        _, dir_path, entry_name = record
        expected_file = f'{index}.json'
        try:
            inner = sorted(os.listdir(dir_path))
        except OSError:
            raise Refused(f'part {index} is missing or unreadable')
        require(inner == [expected_file], f'repeated or unknown part result [{entry_name!r}]')
        inner_path = dir_path / expected_file
        require(not inner_path.is_symlink() and inner_path.is_file(), f'part {index} is missing or unreadable')
        result = read_canonical(inner_path, f'part {index}', result_fields())
        require(
            (result['run_id'], result['run_attempt']) == (run_id, str(best_attempt)),
            f'part {index} is from another run or attempt',
        )
        chosen[index] = result
    return chosen


def passing_count(summary):
    # The gate record has a single count for successful checks. Keep pytest's
    # detailed outcomes in the part reports and logs.
    return sum(int(n) for n in re.findall(r'([0-9]+) (?:passed|xfailed|xpassed)', summary))


def sum_summaries(summaries, label):
    require(summaries, f'no {label} tests ran')
    totals, seconds = Counter(), Decimal(0)
    for summary in summaries:
        totals['passed'] += passing_count(summary)
        for count, word in re.findall(r'([0-9]+) (deselected|warning)', summary):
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


def single_summary(summary):
    require(PART_SUMMARY.fullmatch(summary), 'invalid pytest summary')
    print(sum_summaries([summary], 'single-machine'))


def join(path, run_id, attempt, plan_attempt, tree, results):
    require(
        ATTEMPT_RE.fullmatch(attempt) is not None
        and ATTEMPT_RE.fullmatch(plan_attempt) is not None
        and int(plan_attempt) <= int(attempt),
        'plan attempt exceeds run attempt',
    )
    plan = read_plan(path, run_id, plan_attempt, tree)
    stamp = read_canonical(path + '.started', 'start stamp', ('run_id', 'run_attempt', 'started_at'))
    require((stamp['run_id'], stamp['run_attempt']) == (run_id, plan_attempt), 'start stamp is from another run or attempt')
    require(is_int(stamp['started_at']), 'start stamp is not an integer')
    min_attempt, max_attempt = int(plan_attempt), int(attempt)
    chosen = load_part_results(results, run_id, min_attempt, max_attempt)
    ids_by_file = {}
    for node_id in plan['collected']:
        ids_by_file.setdefault(file_of(node_id), []).append(node_id)
    ran, finished, summaries = Counter(), [], {'suite_summary': [], 'serial_summary': []}
    for part in plan['parts']:
        index = part['index']
        result = chosen[index]
        ids = part['cases'] + [node_id for name in part['files'] for node_id in ids_by_file[name]]
        ran += check_result(result, part, run_id, min_attempt, max_attempt, tree, ids)
        finished.append(result['finished_at'])
        for kind, lines in summaries.items():
            if result[kind] is not None:
                lines.append(result[kind])
    require(ran == Counter(map(pair, plan['collected'])), 'the parts do not cover exactly the collected tests')
    has_suite = any(file_of(nid) != SERIAL_FILE for nid in plan['collected'])
    has_serial = any(file_of(nid) == SERIAL_FILE for nid in plan['collected'])
    if not CHECKOUT_MODE and not DOCS_ONLY:
        suite = sum_summaries(summaries['suite_summary'], 'suite')
        serial = sum_summaries(summaries['serial_summary'], 'serial')
    else:
        if has_suite:
            suite = sum_summaries(summaries['suite_summary'], 'suite')
        else:
            require(not summaries['suite_summary'], 'unexpected suite summary')
            suite = '0 passed in 0.00s'
        if has_serial:
            serial = sum_summaries(summaries['serial_summary'], 'serial')
        else:
            require(not summaries['serial_summary'], 'unexpected serial summary')
            serial = '0 passed in 0.00s'
    seconds = max(finished) - stamp['started_at']
    require(seconds >= 0, 'a part finished before the start stamp')
    print(f'{tree}\n{suite}\n{serial}\nleak=0\nsuite_seconds={seconds}')


try:
    {
        'parse-selection': parse_selection, 'plan': write_plan, 'share': write_share,
        'result': write_result, 'join': join, 'single-summary': single_summary,
    }[COMMAND](*sys.argv[7:])
except Exception as exc:  # Every unforeseen shape is a refusal, never a pass.
    reason = str(exc) if isinstance(exc, Refused) else f'{COMMAND} check failed: {type(exc).__name__}'
    print('merge-gate: ' + ' '.join(reason.split()), file=sys.stdout if COMMAND == 'join' else sys.stderr)
    sys.exit(1)
PY
}

if [[ "$checkout_mode" == 1 ]]; then
  cd -- "$repo"
  tree="$(git rev-parse 'HEAD^{tree}')"
else
  worktree="$scratch/tree"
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
fi

# The test runs write bytecode, even when the caller has turned that off.
unset PYTHONDONTWRITEBYTECODE
export PYTHONPATH=src PYTHONUNBUFFERED=1
if command -v python >/dev/null 2>&1; then
  pytest_python=python
else
  pytest_python=python3
fi
if [[ -n "$py_version" ]]; then
  actual_py="$("$pytest_python" -I -B -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  if [[ "$actual_py" != "$py_version" ]]; then
    refuse_input "expected Python $py_version, got $actual_py"
  fi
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
  if [[ "$checkout_mode" == 1 && "${GITHUB_EVENT_NAME:-}" == pull_request ]]; then
    set -- --durations=10 "$@"
  fi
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
  elif [[ -z "$mode" && ( "$summary" == *' xfailed'* || "$summary" == *' xpassed'* ) ]]; then
    gate_python single-summary "$summary"
    return $?
  fi
  printf '%s\n' "$summary"
  return "$rc"
}

collect() {
  local rc=0
  # The s in -rsE reports a module that skips itself; it has no node ids, so it would vanish from the plan.
  # The E names a file that cannot be loaded, so its error can go back to the writer.
  "$pytest_python" -m pytest --collect-only -q -rsE --disable-warnings -p no:cacheprovider --color=no "$@" \
    > "$scratch/collect.log" || rc=$?
  # Each requested phase must supply node IDs, even if another phase collected tests.
  if [[ "$rc" -ne 0 ]] || grep -q '^SKIPPED ' "$scratch/collect.log" ||
    ! grep -E '^tests/.*\.py::' "$scratch/collect.log" >> "$scratch/collected"; then
    cat -- "$scratch/collect.log" >&2
    printf 'merge-gate: test collection failed, collected no tests or skipped a module (exit=%s)\n' "$rc" >&2
    exit 1
  fi
}

write_result() {
  gate_python result "$results/$part.json" "$run_id" "$run_attempt" "$part" "$tree" "$1" \
    "$suite_summary" "$serial_summary" "$leak_ran" "$leak_rc" "$scratch/suite.xml" "$scratch/serial.xml"
}

if [[ "$mode" == plan ]]; then
  : > "$scratch/collected"
  printf '[]\n' > "$scratch/requested"
  if [[ "$docs_only" == 1 ]]; then
    :
  elif [[ -n "$selection" ]]; then
    gate_python parse-selection "$selection" "$scratch"
    if [[ -s "$scratch/select-suite" ]]; then
      select_suite=()
      while IFS= read -r -d '' item; do select_suite+=("$item"); done < "$scratch/select-suite"
      collect "${select_suite[@]}"
    fi
    if [[ -s "$scratch/select-serial" ]]; then
      select_serial=()
      while IFS= read -r -d '' item; do select_serial+=("$item"); done < "$scratch/select-serial"
      collect "${select_serial[@]}"
    fi
  else
    collect tests --ignore=tests/test_workro_run.py
    collect tests/test_workro_run.py
  fi
  gate_python plan "$plan" "$run_id" "$run_attempt" "$tree" "$WORKRO_GATE_STARTED_AT" "$scratch"
  exit 0
fi

if [[ "$mode" == part ]]; then
  status=failed
  if gate_python share "$plan" "$run_id" "$plan_attempt" "$tree" "$part" "$scratch"; then
    if [[ -s "$scratch/share-suite" ]]; then
      share_suite=()
      while IFS= read -r -d '' item; do share_suite+=("$item"); done < "$scratch/share-suite"
      if [[ "$checkout_mode" == 0 ]] || "$pytest_python" -c 'import xdist' >/dev/null 2>&1; then
        suite_summary="$(run_pytest suite -n auto --dist loadfile --no-loadscope-reorder "${share_suite[@]}")" || suite_rc=$?
      else
        echo "pytest-xdist unavailable; falling back to serial pytest."
        suite_summary="$(run_pytest suite "${share_suite[@]}")" || suite_rc=$?
      fi
    fi
    if [[ -s "$scratch/share-serial" ]]; then
      share_serial=()
      while IFS= read -r -d '' item; do share_serial+=("$item"); done < "$scratch/share-serial"
      serial_summary="$(run_pytest serial "${share_serial[@]}")" || serial_rc=$?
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
  gate_python join "$plan" "$run_id" "$run_attempt" "$plan_attempt" "$tree" "$results" > "$scratch/verdict" || join_rc=$?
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
