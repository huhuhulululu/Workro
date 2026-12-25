Title: 合并已完成、核对时遇到网络或服务短暂出错，运行会自己等一会儿再核对并接着部署，不再立刻停下等人
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/entry_ship.py, tests/test_entry_ship_confirm.py, tests/test_entry_ship_retry.py, tests/test_ship.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_entry_ship_confirm.EntryShipConfirmTests.test_e_passing_faults_of_a_confirmation_are_repeated tests.test_entry_ship_confirm.EntryShipConfirmTests.test_e_only_lines_without_a_kind_are_counted_in_total tests.test_entry_ship_retry.EntryShipRetryTests.test_confirm_repeats_only_passing_lines tests.test_ship.ShipTest.test_s6_repeats_on_a_merged_pull_request_start_nothing
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_entry_ship_confirm tests.test_entry_ship_retry tests.test_s2_entry_ship tests.test_ship_queue
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_ship
Size: about 55 added lines including tests, of which 6 are source.

STATE NOW
- `confirm()` inside `_run` in src/workro/entry_ship.py calls ship for a pull request that was read as merged. Ship then checks the parent and the tree of the merge. This happens on a resumed run and after a ship call that failed after its merge.
- `confirm()` repeats ship only for the two lines in `_WAIT_FOR_SHIP` (`ship_busy`, `merge_unknown`). Any other refusal ends the run at once, also `workro-ship: api_failed network` or `workro-ship: pr_unverified timeout`.
- Before the merge, the main loop of `_run` sorts the same lines with `_repeat_mode(output)`, waits and calls ship again.
- The sweep does not take up such an end (`_RETRY` in src/workro/entry_sweep.py). A person has to resume the run, and the deployment stays pending.

WANTED
Rule: once the pull request was read as merged, `confirm()` repeats ship for exactly the lines that the main loop repeats, and ends at once for every other line.
1. In `confirm()`, replace the test `if not lines or lines[-1] not in _WAIT_FOR_SHIP` with `mode = _repeat_mode(output)`. When `mode` is None, return the reason at once, as today.
2. Count the results with mode "limited" in a new local variable `limited`, which starts at 0 for each call of `confirm()`. The count is a total, not a count in a row. When it is greater than `_LIMITED_REPEATS`, return the reason. Modes "wait" and "quota" are not counted.
3. Pause with `wait(None if mode == "wait" else _quota_pause(repo))`, as the main loop does. When `wait` returns False, return the reason, as today.
4. The start of `deadline` and its shared limit stay as they are.

DECIDED
- Pass the raw output to `_repeat_mode`. Do not compare prefixes and do not write a second table.
- Do not use `calls`, `red_gates` or `last_refusal` in `confirm()`. They belong to the main loop.
- Only exit code 0 of ship or a proven landing confirms a merge. A repeat never does.
- A repeat is safe. For a record in phase merging or complete, `operate()` in src/workro/ship.py only verifies. In every other phase `prepare()` refuses a merged pull request before any dispatch. So a repeat starts no gate and no merge.
- A run can now wait up to the shared limit of 12 hours with the merge done and the deployment pending. This is the behaviour of the main loop and is wanted.

NOT OPEN
- No change to src/workro/ship.py, src/workro/entry_sweep.py, scripts, workflows, docs, or any table or limit in src/workro/entry_ship.py.
- No new option, setting, timer or service.
- The lost answer of the gate dispatch (`dispatch_unconfirmed`) and the collect of cloud writers are other tasks.

TESTS
- tests/test_entry_ship_confirm.py, new `test_e_passing_faults_of_a_confirmation_are_repeated`. Red without the change.
  - `api_failed network`, then success: status done, one deployment, one pause of 10.0. Once on a resume with a merged pull request, and once after a first ship call that failed after the merge.
  - `api_failed network`, then `MISMATCH`: refused with `MISMATCH_REASON`.
  - `api_failed network` three times: refused with that line at the time limit, pauses 10.0, 10.0, 5.0.
  - `pr_not_open`, `dispatch_unconfirmed`, `api_failed not_found` and `api_failed network again`: refused after one call, without a pause.
  - `status_write_failed` four times, with `_quota_pause` patched to 1.0: refused after three pauses of 1.0.
- tests/test_entry_ship_confirm.py, new `test_e_only_lines_without_a_kind_are_counted_in_total`, with `_quota_pause` patched to 1.0. Red without the change.
  - The pull request is open, then merged. Ship answers `gate_failed`, `api_failed network`, four times `api_failed rate_limit`, three times `status_write_failed`, then success: status done, pauses 10.0 and seven times 1.0.
  - The pull request is merged. Ship answers `status_write_failed`, `api_failed rate_limit`, three times `status_write_failed`: refused with `status_write_failed`.
- tests/test_entry_ship_retry.py: rename `test_confirm_still_retries_only_ship_busy` to `test_confirm_repeats_only_passing_lines`. Remove only the expectation that `READ_LINE` ends the run at once. The answers `BUSY`, `READ_LINE`, success now give done. The part with `merge_tree_mismatch` stays. Name the old test in the commit message. Red without the change.
- tests/test_ship.py, new guard `test_s6_repeats_on_a_merged_pull_request_start_nothing`. It is green before and after the change. For each stop point of `interrupt_at` in `dispatch`, `gate`, `comment`, and for main at `MAIN` and at `SQUASH`: mark the pull request as merged and call `invoke()` three times. Each call fails with `pr_not_open` or `dispatch_unconfirmed`. At the end there is one dispatch and no merge request.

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
