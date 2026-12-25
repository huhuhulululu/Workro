Title: 运行全部合入后，后台自动删除它留在远端的写手分支和评审分支，仓库不再堆积上千个旧分支
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/cli.py, src/workro/entry_branches.py, docs/go.md, tests/test_go_branches.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_go_branches.BranchTests.test_landed_run_loses_only_branches_that_are_kept_elsewhere
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_go_scan
Size: about 100 lines including tests, of which 60 are source.

STATE NOW
- No code deletes a remote branch of a run. Every attempt of a writer, every review and every early pull request leaves one.
- The ledgers of a run (`<run>/engine/ledger.jsonl` and `<run>/engine-wN/ledger.jsonl`) have, for a completed attempt, a `receipt` row with status `completed`, `branch` and `commit` (the tip). A `submit` row has only the base in `sha`. A `pr_opened` row has `node` and `sha`, but not the name of the early branch, which is `dispatch.default_branch_for_node(node) + "-pr"`.
- `journal.json` of a run has `status`, `repo`, `children` (each with `pr`) and `merges` (pull request number to merge commit).
- A batch take-back reads `refs/pull/N/head`, never a branch.

WANTED
One rule first: a branch goes only if the run is done and all its pull requests are merged, the branch is still at exactly the commit the ledger recorded, and that commit is kept elsewhere.
1. New module `src/workro/entry_branches.py` with `delete_branches(deps)`. `cli._run_sweep` calls it as its last step, after `_emit(results)`, only when `args.detached`. Nobody waits for a detached scan.
2. Each call cleans at most one run. Go through `entry_sweep._run_folders(deps.read_state_dirs(), deps.default_entry_dir())` in random order, so that a run that always fails holds up no other. Skip a run whose status is not `done`, that has no children, that has a child whose `pr` is not a key of `merges`, or that has the file `branches-deleted`.
3. Hold a non-blocking exclusive `fcntl.flock` on the open `journal.json` of the run meanwhile. Work in a bare repository in `<run>/branches-git`. Make it with `exist_ok=True`, because a killed scan can have left it, and delete it at the end in every case, before the file of step 9 is made: a kill in between must not hide the folder from later scans.
4. From all ledgers of the run take the tips: `branch` to `commit` of completed receipts, and the derived `-pr` name to `sha` of `pr_opened` rows.
5. Read the open pull requests with `ship.Hosted(repo).pages("pulls?state=open", reason)`. A branch that is the head or the base of one stays.
6. Use `repo_push_urls[repo]` and `push_credential` of `exec_local.load_local_exec_config()` through `plan_check.git_remote_opts`. Fetch `refs/pull/N/head` of every child with `--no-tags --filter=tree:0`. The kept commits are `git rev-list` of these heads.
7. Delete `workro/rev-` and `workro/revu-` branches at their recorded commit: the run folder holds the full verdict. Delete any other `workro/` or `claude/` branch only if its commit is a kept one. `workro/rv-` branches therefore stay: a review in the cloud can have more text there than the ledger.
8. Delete with one `git push --porcelain --no-verify`, with `--force-with-lease=<ref>:<commit>` and `:<ref>` for each branch. A branch that moved or is gone is refused by the remote and is no failure: git then exits with an error, but prints a line `Done` and no `[remote rejected]`. Every other error of the push is a failure.
9. After success touch `<run>/branches-deleted`. If a branch was left because an open pull request uses it, delete the others, but do not touch the file, so that a later scan asks again.
10. Every failure prints one line on stderr, leaves the file untouched and changes neither the result nor the exit code of the scan. Each git command has a limit of 60 seconds.
11. `docs/go.md`: say this in one or two sentences in the paragraph about `workro go --sweep`.

DECIDED
- The cleaning is not in the run and not under the scan lock: network calls there would delay a result or cost another scan its resumes.
- The lease of git is the check of the tip. No separate read of the remote before the push.
- An attempt whose commit is not in a merged pull request stays, even if its run is done.

NOT OPEN
- No setting of the repository changes. No new option, setting, timer or ledger row.
- An attached `go --sweep` and `go --sweep --check` stay as they are.
- Batch branches, runs of product repositories that end with open pull requests, runs that were refused or stopped, and local branches and worktrees are other orders.

TESTS
New file `tests/test_go_branches.py`, class `BranchTests(test_go_scan.ScanFixture)`, one test `test_landed_run_loses_only_branches_that_are_kept_elsewhere`. Use a real bare repository as the remote and replace only `ship.Hosted.pages`. Write the rows into two engine folders and drive `go --sweep --detached`. Exit code 0 and result `{}` in every case; before each case an attached `go --sweep` changes nothing and prints no line. The cases in order:
- status `refused`; one of two pull requests not in `merges`: no call, nothing deleted;
- a pull request head that does not exist; a remote whose `receive.denyDeletes` has a bad value (no `Done`); a remote that refuses deletion: one line, nothing deleted, asked again;
- an open pull request that uses one branch as its head and one as its base: the others are deleted, one line, asked again;
- success: those two are deleted too; then no further call.
Deleted: an earlier attempt in the history of the merged head, a `claude/` branch, a branch kept only by the second pull request, `rev-`, `revu-` and `-pr` branches. Kept: an attempt that never landed, `rv-`, `main` in a receipt, a branch that moved, the branch of a failed receipt, a branch of a person at a kept commit. The folder `branches-git`, present before the first case, is gone after each case that got so far. The open pull requests are read only after the result is printed.
No present test changes its expectation.

LANDING
Lands after the order for the temporary files of local attempts. Both add one line at the end of `cli._run_sweep`; keep both, this one last.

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
