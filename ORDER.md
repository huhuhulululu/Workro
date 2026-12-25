Title: Cursor 云端在开工前拒绝任务时，运行自动换下一个地方继续做，不再整单停下
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/cursor_cloud.py, src/workro/dispatch.py, src/workro/slot_hold.py, tests/test_cursor_refusal.py, tests/test_cursor_cloud.py, tests/test_claude_cloud.py, tests/test_dispatch.py, tests/test_writer_next_attempt.py, tests/test_s9_confirmed_stop.py, docs/operator-guide.md, docs/quickstart.md
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_s9_confirmed_stop.CursorConfirmedRejectionTests tests.test_dispatch.FailoverCapWaitTests
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_cursor_refusal
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_cursor_cloud tests.test_claude_cloud tests.test_writer_next_attempt
Size: about 91 added lines including tests, of which 26 are source; at most 100.

## STATE NOW

- `_dispatch_cursor_core` in `src/workro/cursor_cloud.py` runs the Cursor dispatch script. For exits 64 (usage), 65 (secret shape) and 66 (egress gate) with blank stdout it appends a receipt with state `before_submit_point` and status `submit_not_started`, frees the seat, and returns status `rejected`.
- The next block does the same for exit 10 with empty stdout, but returns status `before_submit_point`.
- `dispatch_node` in `src/workro/dispatch.py` writes the event `dispatch_failed` and sets `failure_class` to `pre_submit_failure` only for status `before_submit_point`. `run_json` in `bin/workro-run` returns to the drive loop in `src/workro/slot_hold.py` only on that class, and the loop then routes the next lane. For `rejected` it calls `fail()`. So one 64 or 66 ends the run although other lanes are free.
- In `vendor/legacy/scripts/cloud/cursor-dispatch.sh` 64, 65 and 66 are raised only before the create request is opened, and with nothing on stdout.
- The same function refuses a writer whose branch name is longer than `MAX_TASK_LEN` (48) with `cursor_task_id_too_long`, before any git call or script. That also returns `rejected` and ends the run.
- `failed_lanes` in `src/workro/dispatch.py` leaves a lane with a `dispatch_failed` row out for this and all later attempts of the node; no resume can clear that. After a 64 or 66 today there is only the receipt, so a person can put the cause right and `bin/workro-run --retry-failed` uses the lane again. That must stay possible.
- `docs/operator-guide.md`, sections 9.3 and 9.5, wrongly says that 64, 65 and 66 end as `unknown_submitted` with the seat kept.

## WANTED

Rule: on placement `cursor_cloud`, a refusal of the lane that proves that nothing was submitted leaves that lane out for the node, and the run goes on with the next lane.

1. Exits 64 and 66 with empty stdout return exactly what exit 10 returns now: status `before_submit_point`, `submitted=False`, `retryable=False`, `slot_kept=False`, the reason and the exit code, after the same receipt and the same removal of claim file and prompt file.
2. `cursor_task_id_too_long` returns status `before_submit_point`. Nothing else in that refusal changes; it still makes no git call, runs no script and writes no event itself.
3. A resume with `--retry-failed` offers the lanes again that refused with 64 or 66 before it, on the same attempt and fence. A run whose only lane is `cursor_cloud` goes on that way after the cause was put right. A plain resume does not offer them again.
4. Exit 65 with empty stdout keeps its present end: the receipt, a free seat, status `rejected`, and the run stops.

## DECIDED

- Merge the two nearly equal blocks into one with one set of codes: 10, 64, 65, 66. Only the status depends on the code. The source gets shorter.
- For rule 3 use one ledger row of the present type `supervisor_message` with status `lanes_reopened`, node, attempt, fence and timestamp. `drive_attempt` in `slot_hold.py` appends it just before it computes `failed_set`, only with `a.retry_failed` and only when the node has such a refusal.
- `failed_lanes` ignores the refusals of the node that stand before the last such row. A refusal after the row counts again, so the loop ends.
- A refusal is two rows: the receipt (reason `before_submit_point:cursor_cloud_usage` or `before_submit_point:cursor_cloud_egress_gate`) and `dispatch_failed` (the same reason without the prefix). Ignore both. The receipt alone burns the lane once another lane was submitted on the same attempt and failed.
- Match by these two reasons and the node. Exit 10, `cursor_task_id_too_long` and all refusals of other lanes stay left out after `--retry-failed`.
- 65 stops because the fault is in the order, not in the lane: another lane must not get the same prompt.
- The condition on stdout is the one of exit 10: `not stdout`. Any output, also only white space, means `unknown_submitted` with the seat kept.
- Replace the comment above the codes. It names script lines that have moved; name no line numbers.
- In the guide correct the rows for 64, 65 and 66, add rows for 10 and for these codes with output on stdout, and correct the two reason lists in 9.5. Say there and at `--retry-failed` in `docs/quickstart.md` that lanes refused with 64 or 66 are offered again.

## NOT OPEN

- No other change in `dispatch.py` and `slot_hold.py`. No change in `cli.py`, `bin/workro-run` or below `vendor/`.
- No general rule that `rejected` is a lane failure. `prior_attempt_pending_claim` and ledger blocks keep the seat and must stop.
- Exits 2 to 7 and 9, timeouts and unknown codes stay `unknown_submitted`. Exit 8 stays backpressure.
- No change for `agy_cloud`, and for `claude_cloud` only the name that is too long, because both cloud lanes share that check. No Cursor cloud reviews: `dispatch_node` refuses them before any script runs.
- No new option, setting, timer or service.

## TESTS

- `tests/test_cursor_refusal.py`, `CursorDriverRefusalFallbackTests.test_d_driver_goes_on_with_the_next_lane_after_the_egress_gate_refuses`: run the present driver scenario of `_assert_driver_recovers_from_refused_rework` with a flag. When attempt 1 has been created, the loopback server writes `local_only: true` for the repository into the policy file of the script, so the real gate refuses attempt 2 with 66. Assert: the server got one request; one `dispatch_failed` for `cursor-cloud`, attempt 2, status `pre_submit_failure`, exit code 66, a reason that starts with `cursor_cloud_egress_gate`; submits are attempt 1 on `cursor-cloud` and attempt 2 on `agy-cloud-codex`; no `unknown_submitted`; the PR is opened. The exit 10 scenarios keep all their exact checks.
- `tests/test_writer_next_attempt.py`, two tests in the class that holds `test_in_flight_cloud_claim_does_not_stop_the_other_resumes`, with the present fake lanes; the script key `refusal` sets the reason of the fake lane refusal, default as now.
  - `test_retry_failed_offers_a_lane_again_after_its_settings_refusal`: one lane, refused with `cursor_cloud_egress_gate`. A plain resume launches nothing and stops with `all_lanes_failed`; with `retry_failed` the lane gets attempt 1.
  - `test_retry_failed_offers_the_refused_lane_again_after_the_next_lane_failed`: lane 1 refuses with `cursor_cloud_usage`, lane 2 takes attempt 1 and ends without a delivery, the driver is killed before attempt 2 is claimed. With `retry_failed` attempt 2 goes to lane 1.
- `tests/test_claude_cloud.py`, `test_writer_name_over_the_limit_is_a_lane_refusal`: a writer id of 49 characters on `claude_cloud` gives `before_submit_point`, `cursor_task_id_too_long`, no kept seat and no script call.
- `tests/test_dispatch.py`, `FailoverCapWaitTests.test_reopened_lanes_forgive_only_earlier_settings_refusals_of_the_node`: a table over `failed_lanes`. Forgiven: usage and egress gate, as `dispatch_failed` and as receipt, before the row; also a second refusal before a second row. Not forgiven: `cursor_cloud_refused`, `lane_not_ready`, a row for another node, a `supervisor_message` with status `waiting`, a refusal after the row.
- `tests/test_s9_confirmed_stop.py`, `CursorConfirmedRejectionTests.test_exit_66_with_blank_output_keeps_seat`: exit 66 with only white space on stdout ends as `unknown_submitted` and keeps the seat.
- All are red without the change.
- Present expectations to change, from `rejected` to `before_submit_point`, and nothing else in them: `test_exit_64_rejects_usage_before_submit` and `test_exit_66_rejects_egress_gate_before_submit` in `tests/test_s9_confirmed_stop.py` (`_assert_rejected` gets the status as an argument), and `test_task_id_attempt_cap_48_chars_at_attempt_2_and_9` in `tests/test_cursor_cloud.py` (two places). `test_exit_65_rejects_secret_scan_before_submit` still expects `rejected`.

Threat model: accidental faults on a trusted local machine. Findings that need a hostile local file system or a patched standard library are notes, not blockers.
Rules for the work:
- Python 3.9 must parse the code: no quote of the outer kind inside an f-string.
- No host names, gateway names or account ids in code, tests, fixtures, commit messages or PR text; neutral placeholders only.
- Commit messages: no Co-Authored-By, Claude-Session or other trailers; no URLs. The Workro-Attempt-UUID trailer the engine asks for is allowed; it must stay in the last paragraph. When the text of the engine asks for a line that starts with Cursor-Task, put that line in the same last paragraph, below the trailer, as the very last line of the message.
- Run tests under nice -n 15, one command at a time, nothing in the background, each under 200 seconds. Outside the Verify lines spend at most ten minutes on tests. The full suite is the work of CI; do not run it.
- If a present test states an end which this order removes, change only that expectation and name the test in the commit message. Weaken nothing else.
- Every Verify command passes.
Tests: while the behaviour is right, a missing or weak test case, or a test that is a few seconds slower, is a note. A Verify command or present test that fails, always or sometimes, a present check that became weaker, and ordered behaviour that no test would miss are reasons to reject.
The form of the commit message (order of the trailer lines, blank lines between them, lines a tool adds by itself) is a note, never a reason to reject; the squash drops these lines.
