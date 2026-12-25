Title: 产品仓的 main 自己就过不了某条验收命令、原因又在任务单不能改的文件里时，一轮写手之后就停下并说明是哪条命令，不再白跑三轮
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: bin/workro-run, docs/go.md, src/workro/accept.py, src/workro/accept_core.py, src/workro/accept_policy.py, src/workro/accept_remote.py, src/workro/accept_scope.py, tests/test_accept.py, tests/test_accept_remote_guard.py, tests/test_red_verify_rework.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_accept_remote_guard.GuardSnapshotUnitTests tests.test_red_verify_rework.LocalRedVerifyReworkTests
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_accept
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_red_verify_rework.RedVerifyReworkEndToEndTests.test_red_without_this_change_ends_after_one_writer_and_stays_ended tests.test_red_verify_rework.RedVerifyReworkEndToEndTests.test_red_then_green_opens_one_pr_of_second_commit_after_two_reviews
Size: about 100 lines including tests, of which 48 are source.

STATE NOW
- Three orders in two product repositories used three writer rounds each. A verify command that judges the whole tree was already red on main, over a file outside the allowed files.
- Remote writer: guard_remote_snapshot (accept_remote.py) returns verify_failed; rework_verify_failure (accept_policy.py) starts the next writer until three rounds are used.
- Local writer: accept_worker_result (accept.py) writes a reject row with reason test_red and status rework; each resume goes through resume_rework_state to rework_verify_failure.
- CLAUDE_BASE_FAILURE_PARAGRAPH (cursor_cloud.py) already asks one kind of writer to name such a command in its last commit message. Nothing reads it.
- A red base alone proves nothing: the order may be there to repair it, or its new test does not exist on the base.

WANTED
Rule: the run ends after this writer round, with a text that names the command, only if the writer says that no allowed change can help and the engine sees the same red without the change. Any doubt means the next round, as today.
1. accept_policy.py: constants `RED_WITHOUT_CHANGE = "red_without_change"`, `RED_WITHOUT_CHANGE_LINE = "Red without this change: "` and RED_WITHOUT_CHANGE_RULE. The rule text tells the writer: if a verify command names a file outside the allowed files, fails in the same way on the base commit, and no change to the allowed files could make it pass, finish the work and add to the last commit message, as its own paragraph above any trailer, `Red without this change: <path of that file>: <the whole command>.` Then: `Never write it for a missing tool or network, or when the task asks for that command to pass.`
2. bin/workro-run: the prompt of every writer, on every placement and in every round, holds the rule on its own line after `Base: ...{feedback}`. The file may not grow: it has 380 lines and a test holds that limit.
3. accept_scope.py: `red_without_change(checkout, base, tip, allowed, commands, red, *, git, run) -> bool`. commands ends with the failed one; red is its VerifyResult. True only if all of this holds:
   a. The last commit message of tip alone (`git log -1`) has a whole paragraph that equals the line for exactly this command. Compare after removing backticks and collapsing white space. A path that starts with `/` or `../` does not count.
   b. The exit code is 1 to 125.
   c. The output names no file that path_within_owned_files allows. Remove terminal colour codes and the checkout prefix. Candidates are: words of path characters without a final dot, through `os.path.normpath`; every end of such a word that starts after a character that is no letter, digit or underscore, or after a printed escape such as `\n`, at most 300 characters long; every allowed entry and every file of the tip (`git ls-tree -r -z --name-only`) that is a substring of the output. A name too many only means a next round.
   d. After a forced detached checkout of base (`core.symlinks=false`) in the same directory, and with a new empty HOME made by `tempfile.mkdtemp` beside the checkout, all of commands run again in order; a red earlier one does not stop them. The last one ends with the same exit code.
   e. The named path is a file on the base, and at least one identical output line of both runs names it, here as a whole name and not as a substring.
   Any exception means False.
4. accept_core.py: VerifyResult gets `output: str`, with `repr=False`; `to_dict()` always gives it as "". _run_verify_sequence fills it on a red command. The grouped result in _execute_verify_commands_in_checkout becomes `replace(res, commands_run=all_ran)`.
5. accept_remote.py, guard_remote_snapshot, branch `rc != 0`: when the function says True, the decision gets the extra key `red_without_change: true`. The reason stays verify_failed. Each command of the base run is limited by the time left and by the limit of one command.
6. accept.py, after Gate 3, only for test_red: when the function says True, the row status is red_without_change instead of rework. The reason stays test_red. With verify_groups, use the group of the failed command, up to that command.
7. accept_policy.py: resume_rework_state copies that status into the decision file it already writes. rework_verify_failure raises `ReviewNeedsHuman(f"main is red without this change: {command}; repair main, then send a new order")` after the _delivered check and before any review_rework row. The command goes through _redact_error_text.
8. docs/go.md: one row in the reason table for `needs_human: main is red without this change:`.

DECIDED
- The writer's word is needed because no run of a command can tell a hopeless red from a wrong first repair. The base run is needed because the writer's environment may be broken.
- No new reject reason: is_verify_red must still match, otherwise a resume starts a second writer.
- No new option, setting, list of commands or list of tools.
- "main" in the text means the base commit of the order. The stop is final for that run.
- A local run still ends its first process with `accept <node> failed (rc=1): test_red`; the next resume gives the new text without a writer.

NOT OPEN
- Stopping without the writer's line; comparing with main as it is now; running anything on the base before the writer starts.
- The three-round limit, the review rules, red_ci, the sweep, CLAUDE_BASE_FAILURE_PARAGRAPH.
- Writers whose commit message the engine writes itself keep today's three rounds.

TESTS
Each new test must fail without the source change.
- tests/test_accept_remote_guard.py, `GuardSnapshotUnitTests.test_only_a_red_that_writer_and_clean_base_name_alike_is_red_without_change`: a real git repository and one table. Marked: line and base agree, over an absolute path in colour, while an earlier command is red on the base only and leaves files on both sides. Not marked: no line; a line inside another paragraph; the line only in the base commit; a longer command; another command; a path that is no file, also when the output names it; an absolute path; an output line about `sub/<file>`; an output that also names an allowed file, as part of a longer word, for a new file of the tip in a directory and for one that does not exist; red only because the tip left a file in the checkout or in HOME; another exit code on the base; exit code 126; a command killed by a signal; another output line on the base; `git log` without an answer. The command also prints a byte that is not UTF-8.
- tests/test_red_verify_rework.py, `RedVerifyReworkEndToEndTests.test_red_without_this_change_ends_after_one_writer_and_stays_ended`: bin/workro-run twice, both times exit 20 and the text with the command, one writer in all; the prompt holds the format of the line. test_red_then_green_opens_one_pr_of_second_commit_after_two_reviews also checks that the prompt of round two holds the rule.
- tests/test_red_verify_rework.py, `LocalRedVerifyReworkTests.test_local_red_without_this_change_starts_no_second_writer`: a row with the new status raises ReviewNeedsHuman on resume and writes no review_rework row.
- tests/test_accept.py, test_real_local_git_full_e2e_trusted_audit_review_then_writer_accept: a local acceptance with verify_groups gives reason test_red, status red_without_change, an empty printed output and all commands run; an earlier command there fails when it finds the HOME of the tip again, and the red command passes when the writer's file is still there in the second run. test_worker_self_reported_verify_commands_ignored_when_policy_fails also expects status rework.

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
