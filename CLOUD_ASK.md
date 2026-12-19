# Question: s9rwfam-1-impl needs a test file outside the allowed list

Base: a644856842c0ecf9ca623d1cffb06c6bdf2c23c0. No source change is committed on this branch.

## What blocks the task

R1 (escalate after the first evidence-backed rejection) breaks tests in
`tests/test_s9_rework_writer_fallback.py`. That file is not among the allowed files.
`tests/test_s9_peer_writer.py` also reuses its fixture (`_configure_rework`, `_run_rework`,
`_writer_events`) through `prior_rework`.

To check this, I applied only the R1 change to `writer_escalation`: evidence-backed rejection with
one known family returns `escalated`, and the other branches stay as they are. Then I ran
`tests.test_s9_peer_writer` and `tests.test_s9_rework_writer_fallback` under `nice -n 15`. Both
modules pass at base (17 tests). With R1, 12 tests fail. Four of the failures are in the file I
cannot edit:

- `test_w1_round_three_uses_codex_rewrite` expects routes `[(1, agy, google), (2, agy, google), (3, codex, openai)]`.
  With R1, round 2 is codex. Its evidence-backed rejection then hits R4 (openai rejected in round 2
  of the escalated path), so the run stops at rc 20 (`20 != 0`).
- `test_w3_pin_conflict_names_the_pin` expects submits `[1, 2]`, and with R1 it gets `[1]`.
- `test_w5_changed_pin_reroutes_the_same_round` expects submits `[1, 2]` and `review_round: 3`, and with R1 it gets `[1]`.
- `test_w5_changed_pin_keeps_the_round_three_stop_latched` expects "three reviewed revisions exhausted".
  With R1 the run stops in round 2 with "writer escalation exhausted", because codex was rejected in round 2.

These expectations encode the old timing (switch at round 3), which R1 moves to round 2. I can't
meet them without editing that file. The goal says to stop and report in this case.

## Related point on W6/R4

When codex is legal, the round-2 codex writer gets rejected. Under R4 that stops the run as
needs_human ("needs_human after a rejected openai writer in round 2 or later"), so round 3 is no
longer reached in these fixtures. The existing "round 3" tests in `tests/test_s9_peer_writer.py`
(p3, p4, p6, p7, p9) need more than a shift of route lists by one round. Their review-decision
fixtures (orca `decisions`) need fewer rejects, or the expected family sequence changes. For
example, p4 becomes `[anthropic, google, anthropic]` instead of `[anthropic, anthropic, google]`,
because the round-3 peer route excludes only the round-2 family. Please confirm that changing the
orca `decisions` lists in those fixtures counts as "adding the route answers the earlier switch needs".

## Requested decision

1. Add `tests/test_s9_rework_writer_fallback.py` to the allowed files, with the same limits as
   `tests/test_s9_peer_writer.py`: route lists, round numbers, escalation values and stop text that
   move one round earlier, plus fixture decision lists. Or tell me which of its four tests to drop
   or keep red.
2. Confirm that review `decisions` in the peer-writer fixtures may be shortened so that the
   round-3 tests still reach round 3 under R1.
