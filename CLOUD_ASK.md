# Question: may tests/test_entry_ship_confirm.py be changed?

The task cannot be completed as ordered. A Verify command must pass on
`tests/test_entry_ship_confirm.py`, which is not in the allowed files, and two of its tests
require the pull request reads after `ship_busy` that this order removes.

| Test | What it requires now | What the order requires |
| --- | --- | --- |
| `test_e_busy_retry_deadline_includes_the_merged_pr_read` | after one `ship_busy`: a read, a pause, another read, and no second call of ship (3 reads, 1 call) | after `ship_busy`: a pause, then ship again with no read in between |
| `test_c_merge_seen_after_a_busy_ship_needs_the_record_check` | a read before and after the pause (3 reads, 2 calls) | the same: no read between the busy answer and the next call |

The previous attempt passed them only by recognising the scripted mock in `run()`, which the
review rejected. No behaviour of `run()` meets both the order and these two tests.

## What was checked

A prototype (not committed) was built from the parent of 81b58e9: repo.lock before the first
call to GitHub, no lock file ever removed, `confirm()` unchanged, and a plain loop of pause and
ship on a bare `ship_busy`.

- `test_entry_ship_confirm`: 10 of 12 pass. Only the two tests above fail.
- `test_entry_ship_retry`, `test_ship_lost_answer`, `test_ship_read_retry`,
  `test_s9_ship_main_moved`, `test_s9_ship_fix`, `test_s1b_bot_repo` and `test_s1b_go`: all pass.
- `test_ship` and `test_s2_entry_ship`: present expectations fail, as the order foresees. Both
  files are allowed. They are not updated yet, and the new tests are not written.

## Decision needed

**A (recommended).** Add `tests/test_entry_ship_confirm.py` to the allowed files, for these
expectations only. With them all 12 tests pass on the prototype:

- `test_c_merge_seen_after_a_busy_ship_needs_the_record_check`:
  `pulls=[pull(), pull(MERGE)], ships=[BUSY, MISMATCH, MISMATCH]`. A recorded merge that ship
  does not confirm is still refused with the same reason.
- `test_e_busy_retry_deadline_includes_the_merged_pr_read`: the slow merged read is read 2, with
  `ships=[BUSY, FAILED]` and `pull_count=2`. The read still counts against the limit, and the
  reason, the pause and the reported merge commit stay the same.

**B.** Keep that file as it is and drop the rule of no reads after a bare `ship_busy` from the
phase. Only workro-ship would then stop calling GitHub for a taken lock.

## Please confirm with A

`ShipTest.refuse(preflight=True)` in `tests/test_ship.py` states that a refused real run leaves no
state directory. Taking repo.lock first creates the directory and the lock files, and removing
them breaks the exclusion, as the review found. The plan is to expect only lock files there and no
record, and to keep the check that a check-only call writes nothing.
