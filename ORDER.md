Title: 高风险任务返工后，写过前几轮的模型家族不再先被请来做安全审查，先由没写过这份改动的家族审
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/scheduler_graph.py, src/workro/cli.py, tests/test_scheduler.py, tests/test_s9_peer_writer.py, tests/test_workro_run.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_scheduler.EarlierWriterFamilyTests.test_security_shares_a_blind_family_before_an_earlier_writer tests.test_scheduler.EarlierWriterFamilyTests.test_security_shares_when_every_other_family_wrote_a_round tests.test_scheduler.EarlierWriterFamilyTests.test_security_takes_an_earlier_writer_when_no_blind_family_can_be_shared tests.test_scheduler.EarlierWriterFamilyTests.test_security_waits_for_a_busy_unused_family
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_s9_peer_writer.PeerReworkTests.test_p7_blind_review_seats_exclude_peer_writer_family
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_workro_run.WorkroRunRealEndToEndTests.test_high_risk_rework_runs_every_review_role_for_the_new_tip
Size: about 80 lines including tests, of which 16 are source.

STATE NOW
- `review_exclusion_order` in `src/workro/scheduler_graph.py` yields the sets of excluded families with which the `route` command in `src/workro/cli.py` tries to seat a reviewer, one after the other.
- For the security seat of a high order it first yields every set of `_writer_exclusion_order(detail)`. These end with sets that open the family of an earlier writer round. Only then it yields `detail["security_fallback"]`, the set that lets security share the family of a blind reviewer. No family in that shared choice wrote any round (`resolve_review_exclusion` removes them).
- So after a change of the writer family, with four review families, the author of round 1 gets the security seat of round 2, although a legal family that wrote nothing is free. `test_p7_blind_review_seats_exclude_peer_writer_family` states this end.
- Acceptance already allows that security shares a family with one blind seat. The two blind seats need two different families.
- The loop in the `route` command keeps only the last refusal. `run_json` in `bin/workro-run` waits only when that refusal is `backpressure` with a capacity row, or `no_legal_candidate` with a row that `rework_writer.capacity_exclusion_can_clear` accepts.

WANTED
Rule: an earlier writer gets the security seat only when no family that wrote no round can take it.
1. Order of the sets for the security seat: (a) the sets of `_writer_exclusion_order` that exclude every earlier writer family; (b) `security_fallback`, if there is one; (c) the other sets of `_writer_exclusion_order` in their present order. Each set is asked once. (a) can be empty.
2. `backpressure` for a set of (a) ends the loop and is returned, as today. `backpressure` for the set (b) goes on to (c). Any other reason outside `_REVIEW_FALLBACK_REASONS` for the set (b), such as `seats_unreadable`, ends the loop and is returned.
3. When no set gives a seat, the command returns the last refusal for which the driver can wait: reason `backpressure`, or reason `no_legal_candidate` where `rework_writer.capacity_exclusion_can_clear(excluded, cfg_dir)` is true. If there is none, it returns the last refusal, as today. Without this, a dead shared lane next to a busy lane of the earlier writer ends the run with `needs_human: no_eligible_review_lane`, where it must wait.

DECIDED
- Change `review_exclusion_order` and the loop of the `route` command only. Keep `_writer_exclusion_order`, `resolve_review_exclusion` and the `security_family_defer` branch as they are.
- Read `security_fallback` from the detail of `scheduler.review_exclusion` in the `route` command, next to `earlier_writer_families`, with None for nodes that are no review.
- Do not add `backpressure` to `_REVIEW_FALLBACK_REASONS`: a busy family of (a) is still waited for.
- The cost is accepted: in such a round two families review instead of three.
- Point 3 holds for every seat that uses this loop. A blind seat with a clearable capacity row may now wait where it stopped.
- When an earlier writer takes the seat, its route event keeps the field `review_families`. A shared family gets no such field.

NOT OPEN
- No new option, setting, ledger field, event, timer or text.
- No change of acceptance, signing, merging or the choice of the writer.
- The latest writer stays excluded in every set. A blind seat held by an earlier writer is never shared.
- No order may stop where it is seated or waits today. When every lane is dead, `needs_human: no_eligible_review_lane` stays.

TESTS
All new tests are in `EarlierWriterFamilyTests` in `tests/test_scheduler.py`. Where an answer is fixed, patch `cli.workro_dispatch.route_after_dispatch_failures` by the excluded set and call the real function for all other sets.
- Rename `test_security_shares_only_after_existing_routes_and_never_with_a_writer` to `test_security_shares_a_blind_family_before_an_earlier_writer` and remove the middle expected call `("sec", {"openai", "google", "xai"})`. The seat stays xai.
- `test_security_shares_when_every_other_family_wrote_a_round`: writers google, anthropic, openai; blind seats cursor and xai; usable google, anthropic, xai, cursor. Security gets xai and no `review_families`.
- `test_security_takes_an_earlier_writer_when_no_blind_family_can_be_shared`: writers google, openai; blind seats anthropic and xai. The shared set answers in turn `backpressure`, `no_legal_candidate` with a `lane_inflight_cap` row, and `all_lanes_failed`. With google free, the shared set is asked before the set that opens google, and security gets google with `review_families` ["google"]. With nobody free, the refusal that can be waited for is returned with its rows, whether the shared set or the earlier writer gave it and the other one gave `all_lanes_failed`. When both can be waited for, the last one is returned. `seats_unreadable` for the shared set ends the loop there.
- `test_security_waits_for_a_busy_unused_family`: for the writers openai, and google then openai, `backpressure` for the first set is returned after exactly one call.
- `test_p7_blind_review_seats_exclude_peer_writer_family`: security now goes to openai, no route event of round 2 has `review_families`, and the accept row lists openai, openai, xai. Correct the comment in `configure_peer` about the security seat.
- `test_high_risk_rework_runs_every_review_role_for_the_new_tip`: the accept row lists anthropic, anthropic, xai. Correct the comment about the security seat. Keep the openai review rating: it shows that the round-1 writer is passed over.
- These three present tests state the end that this order removes. Name them in the commit message.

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
