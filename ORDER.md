Title: 审查可以交给空闲的 Cursor 云端去做，不再挤在一台工作站上；云端起不来时，照旧换到下一条通道
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/route.py, src/workro/dispatch.py, src/workro/cli.py, src/workro/cursor_cloud.py, src/workro/slot_hold.py, docs/operator-guide.md, tests/test_s9_claude_cloud_review_backup.py, tests/test_collect_retryable.py, tests/test_cloud_review_delivery.py, tests/test_cursor_refusal.py, tests/test_dispatch.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_s9_claude_cloud_review_backup.ClaudeCloudReviewDispatchAndCollectTests.test_cursor_review_runs_through_the_real_script_or_leaves_the_lane tests.test_s9_claude_cloud_review_backup.ClaudeCloudReviewRoutingTests.test_unmapped_cursor_lane_wins_over_local_and_a_named_environment_never_reviews
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_collect_retryable tests.test_cursor_refusal
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_cloud_review_delivery tests.test_dispatch
Size: about 100 lines including tests, of which 40 are source.

## STATE NOW

- `route._review_placement_deliverable` returns False for `cursor_cloud`, and `dispatch.dispatch_node` refuses such a review with `cloud_review_not_routed`. So no review reaches the Cursor cloud lane, although `cursor_cloud.execute_cursor_cloud_review` and `cursor_cloud.collect_cursor_cloud_review` exist.
- Opening the two gates alone does not work:
  - `cursor_cloud.review_branch_name` gives a task name of 62 to 121 characters. The real script `vendor/legacy/scripts/cloud/cursor-dispatch.sh` takes at most 48 (`MAX_TASK_LEN`) and exits 64.
  - `cursor_cloud._dispatch_cursor_core` passes the reviewed commit as `--base`. The vendor answers HTTP 400 to every commit that is not on main. A branch name starts.
  - `cli.main` sends only a `claude_cloud` review to `collect_cursor_cloud_review`, and only that placement gets the verdict JSON that `accept` reads.
  - A refused start comes back as status `rejected` or `backpressure` without `failure_class`. The driver then stops instead of taking the next lane.
- The present tests use a stand-in script that accepts every start.

## WANTED

Rule: a review may run on a `cursor_cloud` lane that has no named environment, and a review that the Cursor lane cannot start or finish goes to the next lane, where it runs today.

1. A review routed to such a lane starts at the name of the reviewed branch, is collected, and is accepted on the reviewed commit.
2. A start that surely did not happen writes one `dispatch_failed` row for the lane and returns `failure_class` = `pre_submit_failure`.
3. A Cursor verdict that is there but cannot be used (`review_unparseable`) lets the driver take the next reviewer.
4. A Cursor verdict that is there but could not be read is not a dead review. Collect refuses and writes no row, so a resume reads the same verdict. A pushed REJECT must never be lost to one failed git read.

## DECIDED

- `src/workro/route.py`
  - `load_config` sets `config["cursor_environments"]` to the `environments` mapping of `cursor_cloud.load_cursor_cloud_config(local_dir, require_script=False, _validate_cursor_env=False)`, or None when the settings cannot be read.
  - `_route_core` puts it into `rule_args`; `_placement_rule_reason` and `_review_placement_deliverable` take it as a last argument with default None.
  - `_review_placement_deliverable` answers a `cursor_cloud` lane first: True only if the lane's agent is `cursor`, the value is a Mapping, and the lane id is not in it. `DELIVERABLE_REVIEW_PLACEMENTS` and the ranking stay as they are.
- `src/workro/dispatch.py`
  - Remove the refusal `cloud_review_not_routed`. Replace `claude_cloud_review` by one `cloud_review`, true for a review on any placement in `cursor_cloud._CLOUD_ROWS`.
  - `not_started` is true for status `before_submit_point`. It is also true for a review on `cursor_cloud` when `result.submitted is False`, `result.slot_kept` is false and `result.reason` is not in `_NOT_LANE_FAILURE_REASONS`. Use it in place of the status test, both for entering the block and in `pre_submit`.
  - The `else` that writes `dispatch_unknown` becomes `elif result.status != "rejected"`.
  - Add `review_unparseable` to `_REVIEW_DEAD_REASONS`.
- `src/workro/cli.py`: in `collect`, `cloud_review` is true for a review on any cloud placement.
- `src/workro/cursor_cloud.py`
  - `review_branch_name(node_id, nonce, placement="claude_cloud")` returns `workro/rv-<first 16 of nid_tag>-<nonce>` for `cursor_cloud`. The name for `claude_cloud` does not change, so reviews in flight are still collected. Pass the placement in `_dispatch_cursor_core` and in `collect_cursor_cloud_review`.
  - For a review, `--base` is `review_spec["branch_to_review"]`, and the script also gets `--no-tail --no-tail-reason "review delivers one verdict file"`.
  - `tip_sha` is bound to the reviewed commit for every review, on both rows (claim and submit).
  - A review with a named environment is refused with `invalid_cursor_environment` before anything starts.
  - `collect_cursor_cloud_review` calls `_materialize_claude_review_verdict` for both cloud placements.
  - When `_verify_and_read_review_verdict` answers `fetch_failed` for a Cursor review, return `refuse(_FETCH_NO_ANSWER)` and write no row.
  - `_materialize_claude_review_verdict` fetches the branch a second time. When that fetch gives `_FETCH_NO_ANSWER`, return it as the third value; for a Cursor review collect refuses with it and writes no row.
  - `claude_cloud` keeps its present answer in both cases.
- `src/workro/slot_hold.py`: after a dead cloud review the next reviewer starts with `_run_deadline=None`, because a cloud wait can be longer than the run timeout. Other placements keep `review_leg.retry_deadline`.
- `docs/operator-guide.md`: a rework and a review pass a branch name as `--base`; a lane listed in `environments` gets no reviews.

## NOT OPEN

- No new option, setting, service or timer. No change to vendor files, ratings, ranking, caps or `DELIVERABLE_REVIEW_PLACEMENTS`.
- An unclear start (`unknown_submitted`) still stops for a person; see `docs/SECURITY.md`. It must never start a second reviewer.
- Writers on `cursor_cloud` and all `claude_cloud` paths keep their behaviour, except the fresh time for the next reviewer.
- A lane with a named environment never gets a review.

## TESTS

New tests; each must be red without the change:

- `tests/test_s9_claude_cloud_review_backup.py`, class `ClaudeCloudReviewDispatchAndCollectTests`: `test_cursor_review_runs_through_the_real_script_or_leaves_the_lane`. Use the real script copy (`CursorCloudAdapterTests._make_real_cursor_dispatch_copy`) against a loopback server (`_LoopbackServer` of `tests/test_cursor_refusal.py`). The server answers 400 unless `source.ref` is a branch name of the test remote or a commit on main. Cases:
  - approve: one request, no failed lane, the writer tail is not in the prompt, a second dispatch leaves the ledger bytes unchanged, when the first or the second fetch of collect fails the reason is `cursor_fetch_failed`, the next collect gives `approve`, and `accept` accepts.
  - the engine is killed while the start script runs: the next dispatch leaves no failed lane and has no `failure_class`.
  - HTTP 429, and the reviewed branch missing: one request each, then the lane is left.
  - a name that is too long (nonce of 64 characters), and a named environment: no request, and the lane is left.
- same class, the present malformed cases of `claude_cloud` (`malformed_cases`): add two, the first and the second fetch of collect fail. Both still give `invalid_review_verdict` and a failed row.
- same file, class `ClaudeCloudReviewRoutingTests`: `test_unmapped_cursor_lane_wins_over_local_and_a_named_environment_never_reviews`. With `{}` the Cursor lane wins over a live local lane; with the lane listed, and with None, the local lane is chosen.
- `tests/test_collect_retryable.py`: `test_the_local_reviewer_after_a_dead_cloud_review_gets_its_own_time`. After a collect of 5400 s the next reviewer has the full run timeout for `cursor_cloud` and `claude_cloud`, and 0 for `remote-a`. Give the fixture `drive` a `placement` argument.

Present tests that state the removed end; change only this:

- `tests/test_dispatch.py`: remove `test_cursor_cloud_review_not_reachable_from_dispatch_route`.
- `tests/test_s9_claude_cloud_review_backup.py`: in `test_6_unchanged_cursor_cloud_review_refused_and_claude_cloud_implement_unchanged` drop the refusal part and rename the test; the submit row now has `commit` = the reviewed commit.
- `tests/test_cursor_refusal.py`: `test_e_first_attempt_named_environment_review_and_claude_rework_unchanged` expects the reviewed branch name as `--base` of the review.
- `tests/test_cloud_review_delivery.py`: pass `"cursor_cloud"` to `review_branch_name`, expect the short name, and expect three fetches instead of two.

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
