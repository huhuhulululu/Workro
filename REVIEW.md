VERDICT: REJECT
REVIEWED: f88abcfbcc8b72ce2d5c9bd413366b76423f77dd
What was reviewed: the changed order, built literally on this commit. The build is `review/order-build.patch`; its new and changed tests were green. All 17 scripts below ran on it.
To run a script: in a checkout of the reviewed commit, `git apply <this branch>/review/order-build.patch`, then `PYTHONPATH=src python3 -B <this branch>/review/<script>`. Exit 0 = the wrong result is shown. "Older" = the same case on the reviewed commit. There no review reaches the Cursor lane, so every Cursor path is new; claude_cloud is named where it already has the defect.
Line numbers are those of the patched files. Stand-ins are only the vendor, the clock, the capacity readings, one injected failure and, where the script says so, the second reviewer or the route row.

## SERIOUS: a pushed REJECT is lost (against WANTED 4)

S1 SERIOUS. src/workro/cursor_cloud.py:2482 and :2490. A REJECT pushed in time is dropped as late when it is read late.
Path: 1 the reviewer pushes REJECT in time; 2 the fetch fails, the driver dies or the machine sleeps past the limit; 3 the resumed collect compares only its own time with expires_at and writes review_verdict_late without reading the branch; 4 the next reviewer approves; 5 accept accepts.
Shown: `s1_late.py` -> `rows=['review_verdict_late', 'review_approved'] ... accepted=True`. Older: claude_cloud also records late. NOT OPEN covers only a verdict that arrives after the limit.
Repair: past the limit, read the branch head once and judge the commit by its committer time. Change (NOT OPEN): "A verdict that arrives after the wait limit stays late."
New: "A verdict committed after the wait limit stays late. For a Cursor review, when collect starts past the limit or the poll gave no head, read the branch head once more with the normal command timeout. No answer from git: refuse, write no row. A head other than the reviewed commit is verified like any verdict, and past `expires_at` it counts only if its committer time is not after `expires_at`; otherwise `review_verdict_late`."

S2 SERIOUS. src/workro/cli.py:2742 (`retryable`). One failed read is not repeated, and in a high-risk run the stop comes too late.
Path: 1 the blind primary is on Cursor and its REJECT is pushed; 2 one fetch fails, collect refuses, the driver does not repeat; 3 the thread pool still waits for the silent second reviewer until its limit; 4 the resume finds the primary expired (S1); 5 another reviewer approves.
Shown: `s2_not_repeated.py` -> `receipts [(1, 'review_verdict_late'), (2, 'review_approved')]; review accepted: True`. Older: claude_cloud writes a failed row and is not accepted.
Repair: mark this one refusal retryable, so the present collect_within_deadline repeats it; S1 is still needed, because the repeats end at the run timeout. Change: "`src/workro/cli.py`: in `collect`, `cloud_review` is true for a review on any cloud placement."
New: "`src/workro/cli.py`: in `collect`, `cloud_review` is true for a review on any cloud placement, and a cloud review refused with `cursor_cloud._FETCH_NO_ANSWER` is `retryable`."

S3 SERIOUS. src/workro/cursor_cloud.py:2336 and :2365. Two more git commands that fail are read as a bad verdict.
Path: 1 REJECT pushed and fetched; 2 `cat-file -t` fails once (answer not_blob), or `cat-file -e` after the second fetch gives no answer once (answer oversize); 3 a review_unparseable row is written; 4 the new entry in _REVIEW_DEAD_REASONS starts the next reviewer without a person.
Shown: `s3_cat_file.py` -> `1st collect=review_unparseable/not_blob ... 2nd collect=already_collected ... REJECT lost=True`. Older: claude_cloud misreads the same way.
Repair: answer fetch_failed in both places. Change: "In `_verify_and_read_review_verdict` a git command that itself fails (cat-file -p of the commit, diff-tree) answers `fetch_failed`."
New: "In `_verify_and_read_review_verdict` a git command that itself fails answers `fetch_failed`: cat-file -p of the commit, diff-tree, cat-file -t of the verdict file, and the cat-file -e after the second fetch when it gave an error, no result or a negative exit code. A positive exit code of that cat-file -e stays `oversize`."

S4 SERIOUS. src/workro/cursor_cloud.py:2424. A failed local diff while the report is written drops a REJECT that was already read.
Path: 1 the REJECT is read and parsed; 2 one of the two git reads in compute_diff_sha256 fails once; 3 invalid_review_verdict is written; 4 the review loop starts a retry reviewer; 5 its approval passes and the REJECT appears nowhere.
Shown: `s4_diff.py` -> `second reviewer started=['rev-1-verdict-retry'] passed=['rev-1-verdict-retry'] rejected=[]`. Older: same in claude_cloud.
Repair: return _FETCH_NO_ANSWER as the third value. Change: "When that fetch gives `_FETCH_NO_ANSWER`, return it as the third value; for a Cursor review collect refuses with it and writes no row."
New (S4 and S5): "When that fetch gives `_FETCH_NO_ANSWER`, or `compute_diff_sha256` gives an error or no digest, return `_FETCH_NO_ANSWER` as the third value; when writing the verdict file raises `OSError`, return `review_verdict_write_failed` as the third value. For a Cursor review collect refuses with the third value and writes no row. `claude_cloud` keeps its reasons and rows."

S5 SERIOUS. src/workro/cursor_cloud.py:2449. A disk that is full for a moment drops a REJECT that was already read.
Path: 1 the REJECT is parsed; 2 writing the verdict file fails once, the small ledger row still fits; 3 review_verdict_write_failed is final and the run stops; 4 a plain resume stops too; 5 a person's --retry-failed starts a new reviewer. The approval and merge after that were not run.
Shown: `s5_disk_full.py` -> `RESULT: REJECT LOST receipt reason: ['review_verdict_write_failed']`. Older: same in claude_cloud. Repair, sentence and new sentence: see S4.

## SERIOUS: a missing check, and runs that now need a person

S6 SERIOUS. src/workro/slot_hold.py:527 and :542. After a refused Cursor start on a second attempt no plain resume goes on.
Path: 1 attempt 1 of a review is dead; 2 attempt 2 is refused by Cursor (HTTP 429); 3 the only other lane is at its cap until the run deadline, the run stops; 4 the lane is free, the run is resumed; 5 the driver stops with "failed before submit" and asks for --retry-failed.
Shown: `s6_resume.py` -> `resume, lane claude-b free again: stopped: rev-1 failed before submit | next: --retry-failed`. Older: the same setup starts the free lane on a plain resume.
Repair: let first_reroute look at the current attempt only, for a review refused on Cursor. Change: "Other placements keep `review_leg.retry_deadline`."
New: "Other placements keep `review_leg.retry_deadline`. When the refused start of a review was on `cursor_cloud`, `first_reroute` asks only that the current attempt has no submit row. All other cases keep the present condition."

S7 SERIOUS. src/workro/cursor_cloud.py:1823, src/workro/accept_policy.py:1509. Outside `workro go` the Cursor reviewer never gets the task.
Path: 1 a split task is started with bin/workro-run; 2 the Cursor lane wins over a local reviewer, whose text has the task; 3 the prompt holds only commits, nonce and verdict format; 4 the APPROVE passes review_revision and accept, although nobody compared the change with the task.
Shown: `s7_no_task_text.py` -> `cursor go_run=False: task in local spec=True, task in vendor prompt=False, collect=approve, ... accepted=True`. Older: same gap in claude_cloud, which is only a backup. Runs through `workro go` are not affected.
Repair: always store the task text for a Cursor review and add it to the prompt. Change: the line "Allowed files:" (add src/workro/accept_policy.py) and, under DECIDED, a new entry.
New: "A Cursor review gets the task text also outside a go run: `review_revision` calls `save_review_task_text` for `cursor_cloud` always and does not suppress its errors, and `_dispatch_cursor_core` adds that text and the sentence that a diff that does not do what the task asks is a REJECT. Without a stored text the prompt stays as it is; `claude_cloud` does not change."

S8 SERIOUS (narrow). src/workro/dispatch.py:904. A refused Cursor start turns a wait into a stop in a high-risk bin/workro-run.
Path: 1 Cursor refuses the first blind seat (HTTP 429); 2 the local machine is full and only one other family is free; 3 the failed Cursor lane renames two_reviewer_families_unavailable to all_lanes_failed; 4 run_json waits for the first reason but not for the second, so the run stops. `workro go` resumes this by itself.
Shown: `s8_all_lanes_failed.py` -> `result=STOP stops=['route w-rev-blind_primary failed (rc=1): all_lanes_failed']`. Older: waits, then seats the local reviewer.
Repair: do not rename while a lane is only out of local capacity. Change: "Add `review_unparseable` to `_REVIEW_DEAD_REASONS`."
New: "Add `review_unparseable` to `_REVIEW_DEAD_REASONS`. `route_after_dispatch_failures` keeps `two_reviewer_families_unavailable` when the router's own excluded rows contain `local_capacity`."

## MINOR

M1 MINOR (SERIOUS if a fleet/capacity.sh is installed beside the start script; this repository does not ship it). src/workro/cursor_cloud.py:1850. The script's own stops before any request, exit 3 (low quota) and exit 2 (no snapshot directory), become unknown_submitted and stop for a person.
Shown: `m1_exit_2_3.py` -> `requests=0 status=unknown_submitted ... failed_lanes=[]`. New for reviews; writers have it. Repair: treat the script's fixed "not sent" messages like 64 to 66. Change: WANTED 2, "A start that surely did not happen writes one `dispatch_failed` row for the lane and returns `failure_class` = `pre_submit_failure`."
New, added to it: "This includes, for a Cursor review, an exit 3 or 2 with empty stdout whose last stderr line starts with `Cursor 余量不足，未派发`, `无法创建临时目录`, `无法创建引用快照目录` or `无法写引用快照`; every other exit 2 or 3 stays unclear."
M2 MINOR. src/workro/cursor_cloud.py:733. A reviewer that amends its commit between the poll and a fetch loses its verdict. Shown: `m2_stale_head.py` -> `1st=review_unparseable/failed ... WRONG: a readable REJECT was lost`. Older: same in claude_cloud. Repair: treat a moved head as an unread one. Change: "An answer that was read and is wrong (other parent, other files) keeps its present detail."
New, added to it: "`cursor_stale_head` is not such an answer: for a Cursor review treat it like `cursor_fetch_failed` at all three fetches."
M3 MINOR. vendor/legacy/scripts/cloud/cursor-dispatch.sh:707, src/workro/cursor_cloud.py:1823. The script puts a writer's rules first and gives them precedence (all commands green, CLOUD_ASK.md allowed). A reviewer that obeys adds a second commit, and its REJECT becomes review_unparseable. Shown: `m3_preamble.py` -> `cursor then_fix review_unparseable invalid_commit_parent`. New. Repair: explain these rules at the end of the prompt. Change: the sentence on `--base` and `--no-tail`.
New, added to it: "The prompt of a Cursor review ends with: This is a review. The only file you may write is the verdict file. No command has to be green; report a red one in the verdict file and never fix it. Do not write CLOUD_ASK.md. Push one commit once."
M4 MINOR. src/workro/cursor_cloud.py:1823. In a go run the prompt lacks the rule that preferences and old defects are only notes, so a REJECT on a preference alone starts a rework. Shown: `m4_notes_rule.py` -> `cloud REJECT -> review_rejected, REWORK; local notes-only -> approve`. Older: same in claude_cloud. Repair: add the rule. Change: "`claude_cloud` keeps its present answer in all these cases."
New, added to it: "In a go run the prompt of a Cursor review also says: write REJECT only for a demonstrated violation caused by this revision or a departure from the goal; with only notes write APPROVE."
M5 MINOR. src/workro/cursor_cloud.py:2278. A long REJECT reaches the rework writer cut at 60 lines and 400 bytes per line, without a mark. Shown: `m5_cut.py` -> `missing 5/15`. Older: same in claude_cloud. Repair: cut only the ledger field. Change: "`collect_cursor_cloud_review` calls `_materialize_claude_review_verdict` for both cloud placements."
New, added to it: "For a Cursor review it gets all scrubbed finding lines under one total limit of 24000 bytes, with a last line that says when some were left out; the ledger field keeps its present cut."
M6 MINOR. src/workro/accept_policy.py:1900 and :1770. Lines that repeat within one REJECT are removed before the writer sees them. Shown: `m6_repeated_lines.py` -> `report=(3, 3, 3) writer=(1, 1, 3)`. Older: same in claude_cloud. Repair: remove only repeated structured blocker lines. Change: same sentence as M5, and "Allowed files:" (accept_policy.py).
New, added to it: "`rework_revision` and `resume_review_rework` drop only a repeated structured blocker line; every prose line stays."
M7 MINOR. src/workro/dispatch.py:1608. Lane in its 24 h trial, two reviews routed to it at once, first start refused: the second stops with lane_cooldown although another lane is free. Shown: `m7_cooldown.py` -> `STOP dispatch rev-3 failed (rc=1): lane_cooldown`. Older: same in claude_cloud. Repair: return the failure class so that the driver routes again. Change: same sentence as S8.
New, added to it: "A refusal `lane_cooldown` in `dispatch_node` carries `failure_class` = `pre_submit_failure` and writes no row."

NOTES. `n1_missing_or_late.py`: "`review_verdict_missing` at the limit" is seen only with a frozen clock; a real run records review_verdict_late, with the same effect. Write "`review_verdict_late` (`review_verdict_missing` when the test sets the collect time to the submit time)". `n2_trial.py`: in the trial a failed Cursor review also rests the lane for writers for an hour; this is the present breaker.
REPAIRS TRIED: each on its own, except as said here. S2, S3, S4, S5 and M2 together: every REJECT kept, 44 tests of the three collect test groups green. S1, S6, S7 and S8 were not combined with the others.

REFUTED: a review target that does not resolve stops the driver: no real writer produces such rows, only rows edited by hand did.
REFUTED: no command settles an unclear start: true, but decided under NOT OPEN and described in the operator guide.
NOT LOOKED AT: the real vendor service, and how often a real reviewer breaks its prompt.
NOT LOOKED AT: the full test suite, macOS, and a run on Python 3.9.
NOT LOOKED AT: a real merge and deployment after a Cursor review.
