Title: PR 已经合并后，如果确认时碰上网络或额度的临时故障，运行会自己等到恢复再确认并部署，不再停下来等人
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/entry_ship.py, tests/test_entry_ship_retry.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_repeats_a_passing_fault_and_then_deploys tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_stops_at_the_limits tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_waits_until_the_quota_is_reset
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_shares_the_deadline_but_not_the_count_with_the_open_pull_request tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_records_a_landing_that_appears_after_a_passing_fault tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_ends_at_once_for_a_real_refusal
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_entry_ship_retry tests.test_entry_ship_confirm tests.test_s2_entry_ship
Size: about 140 lines including tests, of which 6 are source.

STATE NOW
- `_run` in `src/workro/entry_ship.py` calls its nested function `confirm(child, argv)` when the pull request is already merged and ship has to check the parent and the tree of that merge. This happens in a resumed run, and in a run whose own ship call merged and then failed.
- `confirm` repeats ship only when the last line of ship is in `_WAIT_FOR_SHIP` (`ship_busy`, `merge_unknown`). Any other line ends the run at once, for example `workro-ship: pr_unverified timeout`.
- The run then ends as refused with `ship_refused: workro-ship: pr_unverified timeout`. `entry_sweep.py` does not take up this reason. The merge is correct but not deployed until a person resumes the run.
- While the pull request is open, the loop in `_run` already repeats such lines through `_repeat_mode(output)`, `_quota_pause(repo)` and `_LIMITED_REPEATS`.
- A repeat is safe here. For a record in phase `merging` or `complete`, ship only checks and writes commit statuses: no gate, comment or merge request. For a record in an earlier phase it refuses the merged pull request, for example with `pr_not_open`.

WANTED
Rule: `confirm` decides about a repeat with `_repeat_mode(output)`, the table that already holds for an open pull request, and no longer with `_WAIT_FOR_SHIP`.
1. Mode None: return the reason at once, as today. Pass the whole output to `_repeat_mode`, not its last line.
2. Mode "limited": count these refusals in a local counter of this call of `confirm`. Repeat at most `_LIMITED_REPEATS` times in total, so four calls of ship. Other lines in between, or another limited reason, do not start the count again. Calls made before the merge was seen do not count. Check the limit before the pause.
3. Modes "wait" and "quota": repeat until the deadline of the phase. They are not counted.
4. The pause is `wait()` for mode "wait" and `wait(_quota_pause(repo))` for the other two modes. `_quota_pause` returns None when no quota is used up. That gives the ordinary pause.
5. The deadline is set as today: only when it is None, from `started`. When `wait` returns False, return the reason of the last refusal.
6. Unchanged: rc 0 or a landing ends `confirm` without a refusal and returns the landing. The reason text is `ship_refused: <last line>`, or `ship_refused` for an empty output.

DECIDED
- A fault that never passes is reported at the limit of the phase (12 hours by default), no longer at once. The loop for an open pull request does the same.
- `gate_failed` and `status_write_failed` are limited reasons and get the same three repeats. No repeat starts a gate.
- `_WAIT_FOR_SHIP` stays: `_repeat_mode` and the loop for an open pull request use it.

NOT OPEN
- No change to `ship.py`, `entry_sweep.py`, `_repeat_mode`, `_quota_pause`, the reason tables, any limit, option, workflow or document.
- The lost start of the merge gate (`dispatch_unconfirmed`) stays a stop for a person.
- A failure status that stays on a head whose record is `complete` is not part of this order.

TESTS
All in `tests/test_entry_ship_retry.py`, class `EntryShipRetryTests`. Each new test fails without the change. Use the present fixture: `record()`, `run_phase()`, `quota_answer()`, `pull(MERGE)`, wait 25 s and poll 10 s by default. A helper `confirm(*lines, **kwargs)` sets `merges` to {}, removes `deploy-*` in `self.root`, resets the mocks, lets ship answer with the lines and then with success (rc 0 and a line of mail text), checks that deploy ran exactly when the run is done, and returns status, reason and the number of ship calls.
- `test_confirm_repeats_a_passing_fault_and_then_deploys`: the same line twice, then success, gives done with 3 calls and pauses 10, 10. Lines: `ship_busy`, `merge_unknown`, `main_moved`, `head_landed` without a landing, `landing_unverified squash_mismatch`, `api_failed server_error`, `pr_unverified timeout`, `run_binding_mismatch network`, `git_fetch_failed no_answer`, and an output of two lines, `failure_status_unconfirmed` and then `api_failed server_error`. The quota is not read for these. It is read twice for `pr_unverified rate_limit` and for `status_write_failed`.
- `test_confirm_stops_at_the_limits`: a lasting `api_failed server_error` and a lasting `api_failed rate_limit` give refused after 3 calls with pauses 10, 10, 5. The same number of calls holds for a lasting `status_write_failed`. `ship_busy`, `api_failed server_error`, then a lasting `pr_unverified timeout` give refused with the last line after 3 calls. With a wait of 600 s: each reason in `LIMITED_REASONS`, when it lasts, gives refused after 4 calls, 3 pauses and 3 reads of the quota. Two `status_write_failed`, one `gate_failed`, then `status_write_failed` give refused after 4 calls. Two `status_write_failed`, then `ship_busy`, `api_failed rate_limit`, `api_failed server_error`, then lasting `status_write_failed` give refused after 7 calls. Three `status_write_failed` and then lasting `gate_failed` give refused with `gate_failed` after 4 calls. Five `api_failed rate_limit` and then success give done after 6 calls.
- `test_confirm_waits_until_the_quota_is_reset`: with the time at 1000 and a core quota used up until 1040, one `api_failed rate_limit` or `status_write_failed` gives done with the one pause 45.0 (wait of 100 s). With `api_failed server_error` before and after that line the pauses are 10, 45, 10. That line twice, with resets at 1040 and then 1010, gives pauses 45, 15.
- `test_confirm_shares_the_deadline_but_not_the_count_with_the_open_pull_request`: `merge_failed` while the pull request is open, then merged, three `status_write_failed` and success give done after 5 calls (wait of 600 s). A lasting `api_failed server_error` that began on the open pull request, which is merged after the first pause, gives pauses 10, 10, 5. In a resumed run where the read of the merged pull request itself takes 16 s, the only pause is 9.
- `test_confirm_records_a_landing_that_appears_after_a_passing_fault`: `api_failed server_error`, then `head_landed` or success while `deps.landing` now answers `ship.Landing(9, LAST)`. The run is done, `merges` holds LAST for the pull request, and `close_landed` is called once with batch 9.
- `test_confirm_ends_at_once_for_a_real_refusal`: one call and no pause for `merge_tree_mismatch`, `merge_parent_mismatch`, `merge_unverified`, `pr_not_open`, `evidence_mismatch`, `run_binding_mismatch` without a kind, `dispatch_unconfirmed`, `ship_unverified`, `pr_unverified not_found`, `api_failed refused_credentials` and an empty output. The same holds for `status_write_failed` with one space behind it, because the whole output goes to `_repeat_mode`. `api_failed server_error` or `status_write_failed`, and then `merge_tree_mismatch`, give refused with `merge_tree_mismatch` after 2 calls.
- Extend the present `test_limited_reason_resets_for_the_next_pull_request`: with both pull requests merged already and a ship record for each, `status_write_failed` twice and then success for each gives done after 6 calls (wait of 600 s). `record()` takes the head as an argument for this. This case also fails without the change.
- These replace `test_confirm_still_retries_only_ship_busy`, which states that `api_failed server_error` ends `confirm` after one call. Remove it and name it in the commit message. Its cases `ship_busy` and `merge_tree_mismatch` live on in the new tests.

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
