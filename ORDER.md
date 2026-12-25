Title: 高风险任务被盲审退回的那一轮，写手也能同时拿到安全审查的意见，不用再多等一轮
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/accept_policy.py, bin/workro-run, tests/test_accept_policy.py, tests/test_workro_run.py, tests/test_s9_peer_writer.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_accept_policy
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_workro_run.WorkroRunDriverReviewTests tests.test_workro_run.WorkroRunRealEndToEndTests.test_high_risk_rework_runs_every_review_role_for_the_new_tip
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_s9_peer_writer.PeerReworkTests.test_p7_blind_review_seats_exclude_peer_writer_family
Size: about 100 lines including tests, of which 39 are source.

## STATE NOW

- `review_revision` in `src/workro/accept_policy.py` runs the seats `blind_primary` and `blind_secondary` side by side and waits for both. The writer already gets the findings of both.
- The seat `security` starts only when both blind verdicts pass. When a blind seat refuses, the security review of that commit never happens, so its findings come one round later or more. Three refused rounds end the run (`MAX_REVIEW_ROUNDS`).
- The router (`_latest_writer_exclusion` in `src/workro/scheduler_graph.py`) needs both blind seats to have returned, not to have passed. It needs no change.
- `rework_revision` already hands over every row of `rejected`, and `dispatch.reject_for_rework` already stores every one for a resume.

## WANTED

Rule: when both blind seats returned a valid verdict and at least one refuses, the security seat reviews the same commit too, and its findings go to the writer in the same round. In such a round it can only add findings. It can never hold back, delay into another round, or replace the refusal of a blind seat.

1. Both blind verdicts pass: exactly as today, with every present effect of a security refusal, error, malformed verdict, moved tip or missing route.
2. Both blind verdicts are valid and one refuses: run `review_one(slots[2])` once, after both blind seats returned. Add its outcome only when it has a verdict and no error, its `diff_sha256` equals that of the blind verdicts, and `_writer_dispatch_takes(goal, text)` is true for the verdict text joined with `dispatch.review_feedback(...)`, because the writer gets the one or the other.
   `_writer_dispatch_takes` is a new small function in `src/workro/accept_policy.py`. It answers whether the next writer dispatch accepts the text. The engine refuses the shapes of `exec_local._contains_secret_shape`. The scripts `vendor/legacy/scripts/cloud/agy-dispatch.sh` and `cursor-dispatch.sh` refuse a whole prompt for any of these too; copy their shapes and their left boundary (no letter, digit, `_` or `-` before the shape) into one compiled pattern with ASCII classes:
   - the word `password` in any letter case or the name `_authToken`, followed by an equals sign (after the first one also a value), tokens that start with `ibk_`, `sk_live_`, `sk_test_`, `xox?-`, `AIza`, `AKIA`, and a dotted `eyJ` token;
   - control characters except tab and newline, U+2028 to U+202E, U+2066 to U+2069;
   - each pair of neighbouring words, with its hyphen, of `DEFAULT_READY_MARKER` and `DEFAULT_DONE_MARKER` in `agy-dispatch.sh`;
   - a base64 copy of `-----BEGIN` at each of the three byte offsets;
   - more than 60000 bytes. Require `goal` plus `text` below 40000 bytes as UTF-8.
   A text that is not UTF-8 may raise; point 3 drops it. Do not use the redaction patterns of `remote_dispatch`: they also hit harmless findings such as `db_password = x` or `sk-learn`.
3. In case 2 drop every other end: `Exception`, `SystemExit` (no route, failed dispatch), malformed, wrong binding, other diff. Continue with the blind refusals. Do not set `retry_slot`, `status` or `stale_binding_retried`, and do not call `binding_moved` again.
4. In case 2 retire a returned but unusable security verdict with `_reject_review(history, <security node>, "invalid_verdict", ...)`. Otherwise a resume takes it for a stale verdict and runs both blind reviews again. Never retire a usable one, passing or refusing.
5. In case 2 start the seat only when the cap of the plane `local` (key `plane_caps` in `limits.json`) is above 1. A review that ends unresolved keeps its seat; with one local seat the next round could not be reviewed. Read the file in a small helper `_spare_local_seat(config_dir)` with `policy.read_optional_config_object` and `route._parse_plane_caps`. Give `review_revision` a keyword `config_dir=None`; `bin/workro-run` passes `config_dir=cfg_dir` on a present line. An unreadable or invalid file means: do not start the extra review.
6. `writer_escalation`: when `rejected` holds a blind row, decide by the blind rows alone. Leave out rows whose review id ends in `-security` or `-security-verdict-retry`. When only security refused, decide by that row, as today.
7. A blind verdict is malformed, wrongly bound or stale: security does not start, as today.

## DECIDED

- Run the extra review on a one-worker `ThreadPoolExecutor`, like the blind seats. On the main thread its dispatch turns a SIGTERM into a `SystemExit`, which the `suppress` of this branch would swallow.
- The final gate stays as it is: a high order lands only with all three seats passing on the same commit.
- The extra review also runs with `--no-rework` and in the third round. The person who takes over then has its findings.
- `bin/workro-run` has a hard limit of 380 lines. Add no line there.

## NOT OPEN

- No change to `MAX_REVIEW_ROUNDS`, the router, the scheduler, the review prompts, the seat accounting or the acceptance.
- Do not start security before both blind seats returned.
- No new option, setting, timer or service.
- Do not write the refused shapes literally into the commit message or a report: a later prompt that quotes them would be refused.
- Not asked: showing reviewers the findings of an earlier round.

## TESTS

- New in `tests/test_accept_policy.py`, class `TestReviewCoordinationClock`: `test_refused_round_takes_security_findings_but_never_depends_on_them`. It calls `review_revision` with a fake `drive`. Each security answer runs twice, once with `blind_primary` refusing and once with both blind seats passing:

| security answer | a blind seat refused: seats in `rejected` | both blind seats passed |
| --- | --- | --- |
| a refusal that names `db_password = x` and `sk-learn` | primary, security | security |
| a refusal, one local seat | primary | security |
| a refusal with a token shape in `findings.json` | primary | security |
| a structured refusal with a token shape, next to a clean `findings.json` | primary | security |
| a refusal with one of: a lone surrogate, U+2028, a text that passes 40000 bytes only together with the goal, a text that hits the last entry of `exec_local_model._SECRET_PATTERNS`, and each token, marker and base64 shape listed in point 2 (one case each) | primary | security |
| approve | primary | none |
| approve, the tip moves during the review | primary | `(None, [])` |
| a refusal for another diff hash | primary | `(None, [])` |
| malformed file | primary | `(None, [])` |
| another tip | primary | `ReviewRejected` |
| receipt with exit code 1 | primary | `ReviewRejected` |
| `SystemExit` | primary | `SystemExit` |

  For every list result, check that the state has none of `retry_slot`, `status`, `stale_binding_retried`, `reviewing`, that the review clock started, that a second call on the same ledger gives the same refusals, and that no blind seat and no usable security verdict was retired. Let the fake raise when the extra review runs on the main thread. Build every shape from parts, so that the leak scan stays clean.
- Extend the "without any findings text" case of `writer_escalation` in the same file: a bare blind refusal plus a security finding gives `same_writer`, for both id endings; the security finding alone gives `escalated`, and so does a bare primary refusal plus a finding of `rev-blind_secondary-verdict-retry`.
- `tests/test_workro_run.py`, `test_high_risk_rework_runs_every_review_role_for_the_new_tip`: this order removes the end "no submit for high-rev-security". Add a third decision with a security finding, expect it in the prompt of the rework, and expect exactly one submit for `high-rev-security`. Name this test in the commit message.
- `tests/test_s9_peer_writer.py`, `configure_peer`: the list of answers needs one more refusal for the added seat. No assertion changes.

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
