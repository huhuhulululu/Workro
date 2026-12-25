VERDICT: APPROVE
REVIEWED: 7a13a1d2b2d87574903b69a367d2dd52e46a5f33

No SERIOUS finding. One MINOR finding (one wrong comment) and four NOTES on weak tests are confirmed by runs.
The only shipped code file that changes is the deleted src/workro/w4_verify.py. Nothing in bin, scripts, skills,
src, config, catalog, vendor or the workflows named it, its page or its example.
WORKTREE below is a checkout of the reviewed commit. "Older" is 163dea9; "merged" is f88abcf with this branch.

## Confirmed finding

MINOR - src/workro/plan_check.py:1170 - the text still names a verifier that is gone.
- Path: 1. The branch deletes w4_verify.py, the only code outside record_ci_run that read ci_run_map.
  2. The docstring of record_ci_run still says that it writes "verifier input".
  3. A reader looks for a verifier that does not exist. No run changes.
- Command: `python3 -B review/docstring_reader.py WORKTREE`
- Output: `code that reads ci_run_map outside record_ci_run: NONE`
- New: on the older version the sentence was true; the script names w4_verify.py:2135 there. Merged: as reviewed.
- Repair: replace "verifier input" with "CI record" in that docstring.

## Confirmed notes (the behaviour is right, only a test is weak; they do not count against the branch)

NOTE 1 - tests/test_w4_regate.py:641 - "every writer is reviewed" is not checked.
- Path: run the real replay, remove all review rows from its ledger, run the two tests of the module: they pass.
- Command: `python3 -B review/review_rows.py WORKTREE`
- Output: `all review rows removed: tests PASS` / `review of task 3 is no-go: tests PASS`
- New: the older module fails on both. The real ledger has an accepted review for all 9 writers, and other
  tests still show that a missing or negative review stops the acceptance or the PR.
- Repair: also require for each writer an accepted review of the PR head, recorded before pr_opened.

NOTE 2 - tests/test_w4_regate.py:641 - the replay does not check that a child starts after its parent, or that t10 ran.
- Path: move the submit row of t06, t08 or t10 before the receipt of t01, or drop the receipt of t10: the tests pass.
- Command: `python3 -B review/order.py WORKTREE`
- Output: `t08 submitted before parent t01 finished: passes` / `t10 (VM) has no receipt: passes`
- New: the older scorer noticed all four changes. The driver itself still refuses an unmet dependency
  (resource edges ignored: the replay goes red; the edge of the VM task ignored: a test in test_workro_run goes red).
- Repair: assert that each child's submit row comes after the receipt of t01 and that t10 has a completed receipt.

NOTE 3 - tests/test_w4_regate.py:663 - "starts each task on its recorded base" compares only the record.
- Path: put a wrong commit into all writer submit rows: the tests pass. A wrong base_pinned row is noticed.
- Command: `python3 -B review/start_base.py WORKTREE`
- Output: `writer submit sha = 000..0 - ran 2 failed []`
- Already there: the older module misses it too; only the test name is new. In the real run all 9 are equal.
- Repair: also compare the sha of the submit row with the pin.

NOTE 4 - tests/test_w4_regate.py:641 - no test that we ran notices three lost timestamps.
- Path: let Ledger.append_many lose "timestamp" on accept/review, handover/implement and submit/vm_accept rows.
- Command: `python3 -B review/lost_timestamps.py WORKTREE all`
- Output: `lost=all rows=19 tests=tests.test_w4_regate: NOT NOTICED (OK)`
- New: the older module has 2 failures with the same change. The real code writes all three timestamps.
- Repair: assert a timestamp on these three kinds of rows in the replay test.

## Checks that found nothing wrong

- Merge with f88abcf is clean. The seven touched test modules: 391 tests OK on the reviewed and on the merged version.
- All 245 test modules of the merged tree: no module is red there and green on f88abcf (three are red on both here).
- Test selection and the plan mode of merge_gate.sh run on the merged tree; no deleted file is named, also not in
  the weight table. The line for test_w4_regate.py (157 s) still fits, because the ten-task replay stays.
- State written by the older version (run-metadata.json, ledger) is continued by the new one with the same result.
- 32 mutations of record_manifest_nodes, record_task_base and record_ci_run, and 72 of the shared functions that
  stay: none was noticed only by deleted tests.
- drift-check.sh --apply into an empty place (with a stand-in for rsync): drift=0 for the older and merged trees.

## REFUTED

- "ci_run_map, runs and manifest_batches have no reader left": true, but no wrong result; nothing in the engine called the old reader.
- "A batch may wait up to 300 s only to write CI rows": the same wait, message and result on the older version.
- "The commit message is wrong that no command uses the module": it was its own manual command; nothing else called it.

## NOT LOOKED AT

- macOS: only the selection for it was run. Python 3.12: not run. Python 3.9: only a part of the touched tests.
- The part and join modes of merge_gate.sh on the merged tree, and any hosted workflow run.
- A real deployment, deploy-main.sh from start to end, and a whole `workro go` run upgraded half way.
- The replay on a machine much slower than this one (it passed here under heavy load).
- Private scripts or notes outside the repository that may call the removed command by hand.
- Commits that came onto nine/keep after the reviewed one.
