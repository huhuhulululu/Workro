VERDICT: REJECT
REVIEWED: c73642d55d73574d1903e424abed76923c4eda5b

No path to lost work was found: every branch that the scan deletes has its commit kept elsewhere (proof below).
The rejection rests on finding 1 alone. It needs a live agy_cloud lane and the workflow repository in the scope of its
ref check. If that never holds in the real installation, finding 1 does not apply and only MINOR finding 2 remains.

## CONFIRMED

1. SERIOUS. src/workro/entry_branches.py:71 (push), with vendor/legacy/scripts/cloud/agy-dispatch.sh:2130 and 2614-2628
   (verify_cloud_refs_scope). The deletion makes a correct cloud attempt of another run fail, and a person is needed.
   Condition: a live lane with placement agy_cloud. docs/quickstart.md shows it live; config/lanes.json ships it as not
   live. The workflow repository is the task repository or is listed in WORKRO_ATTACHED_REPOS.
   Path: (a) The dispatch of the writer stores all refs of the task repository and of the attached repositories.
   (b) While the writer works, any go run, also one for a product, starts the detached scan. The scan deletes the
   branches of an old landed run. (c) The writer pushes a correct commit. The check finds a ref "deleted" and ends
   with 24. (d) The ledger gets a backpressure receipt without the commit. Each later collect compares with the same
   old snapshot and ends the same way. docs/operator-guide.md:22 asks a person to restore the refs. The commit itself
   stays on its branch.
   Command: python3 -B review/cloud_ref_scope.py (real driver, real dispatch script, real scan; false agent programs)
   Output, part control: receipt completed, pushed, exit 0, commit recorded.
   Output, part scan: receipt backpressure, ref_scope_or_snapshot, exit 24, commit not recorded; action "deleted";
   the same order run again: ref_scope_or_snapshot again.
   New or old: the trigger is new. On the merge base the part scan is collected as pushed. The strict check is old: the
   part other, where another run only creates a branch, ends with 24 on both versions. New is that product runs alone
   now change refs of the workflow repository, once for each old landed run until all are cleaned.
   Smallest repair: delete_branches does nothing while a known ledger has an unsettled attempt with placement
   agy_cloud; a later scan does the work (not tried; a short window between this check and the push remains).

2. MINOR. src/workro/entry_branches.py:74. A push that failed over HTTPS is taken for success, against steps 8, 9, 10.
   Path: (a) Reading the refs succeeds. (b) The request with the deletions is cut or answered with 500, 503 or 403.
   (c) git 2.43 exits with 1 and reports on stderr, but prints Done on stdout and no line for any branch. (d) Line 74
   reads only stdout and sees success. branches-deleted is made, no line is printed, and no later scan asks again.
   All branches of the run stay until a person finds them. Nothing is lost and no run stops, so this is MINOR.
   Command: python3 -B review/https_push_done.py (real scan, local HTTPS remote with push_credential)
   Output: push fault cut: rc=0 stderr='' marked_deleted=True branches_left=2/2; next healthy scan: ... branches_left=2/2
   Output without a fault: branches_left=0/2. The faults 500, 503 and 403 give the same result as cut.
   New or old: new; the module does not exist on the merge base.
   Smallest repair: demand one line for each pushed branch, either "-" or "[rejected] (stale info)", in place of Done.
   Tried: all four faults then print one line and make no file, the next scan deletes both, tests.test_go_branches passes.

## PROOF FOR EACH KIND OF BRANCH (T = by test or script, R = by reading)

- Writer branch workro/<run>-N-impl, also later attempts: goes only if the recorded commit is in the history of
  refs/pull/N/head of a child whose number is in merges (T). An attempt that never landed stays (T).
- Adopted claude/ branch: the same check; the receipt holds the adopted name and its commit (T, R).
- Derived -pr branch: early_ci uses the same name function, and pr_opened.sha is the delivered tip (R); same check (T).
- workro/rev- and workro/revu-: the collector accepts one added file on top of the writer tip and stores its bytes in
  the engine folder before it writes the completed receipt; no code was found that deletes that folder (R).
- workro/rv-: stays, because its commit lies on top of the writer tip and is not a kept one (T).
- What is on main is the squash of the pull request; the exact commits are kept by refs/pull/N/head, not by main.

## REFUTED

- A writer branch can start with workro/rev-: no, a go node starts with 16 hex digits and ends with -impl.
- A branch that moved, or moves during the push, is deleted: no, the lease refuses it, also over HTTPS.
- A branch that is gone blocks the others: no, only its own line is refused.
- A run with several parts loses branches early: no, the parent has no children and each part is judged by itself.
- A batch or a take-back needs a member branch: no, both work with commits or refs/pull/N/head.
- Another repository or a run that is not done is cleaned: no, both are skipped before any call.
- A pull request opened after the list was read loses work: no, a short window exists, but the commit stays kept.
- An older or damaged journal (no merges, null, pr as text, a list) causes a deletion or a stop: no, it is skipped or read right.
- Two scans at once harm each other: no, six at once over four runs cleaned each run once.
- The lock on journal.json stops a driver: no, no other code locks that file and a rename is not blocked.
- A killed git leaves a child that deletes more: no, it can only finish the same leased deletions.
- A deletion during a fetch of all heads stops a dispatch: no, not with protocol version 2, which git uses here.
- A present check or test became weaker: no, no present test changed; 240 runs under load gave no failure.
- Python 3.9 cannot run it: no, both Verify commands pass with 3.9 and with 3.10 to 3.14.

NOTE: no test covers push_credential, the 60 second limit or the check for an empty commit; the code of each is right.

## NOT LOOKED AT

- The real hosted remote: branch rules, or a limit on the number of refs in one push. No request was sent to it.
- The real configuration: whether agy_cloud is live and which repositories are attached. This decides finding 1.
- Git versions other than 2.43.0, macOS, and a remote over ssh.
- Ledger rows from versions older than the 50 commits before this change (shallow clone).
- The complete test suite. A full workro go with real agents.
