# CLOUD_ASK: F3 (`tests/test_s9_peer_writer.py` p7 `three_reviewer_families_unavailable`)

## Factual mismatch at round 2 head

F3 requests:
> In `tests/test_s9_peer_writer.py` p7 add an assertion that stderr contains `three_reviewer_families_unavailable`.

At the round 2 head (base `d4998bf09ecb7e79436437aa1ad1421e1aa1bc76` + cherry-picked `53d3f76` and `aec1a2c5369aeeea4ee2adc355b8f06f56089e2d`), running `PeerReworkTests.test_p7_peer_round_refuses_review_when_writer_family_is_needed` produces stderr containing `peer round 2`, `no_legal_candidate`, `writer_family`, and `missing_security_review`, **not** `three_reviewer_families_unavailable`:

- `src/workro/scheduler_graph.py:resolve_review_exclusion` only returns `three_reviewer_families_unavailable` when `pool` cannot supply 3 distinct non-writer families (or `pool - excluded` is empty). With `candidate_families=None`, `pool` defaults to `DEFAULT_CANDIDATE_FAMILIES` (`{"openai", "anthropic", "google", "xai", "cursor"}`, 5 families).
- In `p7` (`reviewer_shortage=True`), round 1 writer is `anthropic`, round 2 peer writer is `google`, and round 2 blinds take `openai` and `xai`, leaving `"cursor"` eligible inside `scheduler_graph.py` even though `p7`'s `routing.json` only configures `google`, `openai`, and `xai`.
- `src/workro/cli.py` creates `Scheduler` without passing configured routing families as `candidate_families`, so `scheduler.review_exclusion("r-rev-attempt-2-security")` does not block. `src/workro/cli.py` then calls `src/workro/route.py:route(..., required_reviewer_families=1)`, which finds 0 legal ratings in `routing.json` and returns `no_legal_candidate`. `src/workro/accept_policy.py` then raises `ReviewRejected("missing_security_review")`.

## Out-of-scope files needed to emit `three_reviewer_families_unavailable`

Emitting `three_reviewer_families_unavailable` from `workro route` when `routing.json` lacks a third non-writer reviewer family requires editing `src/workro/cli.py` and/or `src/workro/route.py`, neither of which is in the allowed files list.

## Completed work and question

- F1, F2 (including the unconditional-keep mutation check), and the remaining parts of F3 (`accept_remote.py:_security_receipted` comment and `scheduler_graph.py:_direct_writer_exclusion` refusing high-tier reviews with no upstream writer) are implemented and verified.
- `tests/test_s9_peer_writer.py` was left unchanged rather than adding a failing assertion or modifying out-of-scope files.
- Question: Should `p7` assert the current stderr markers (`peer round 2`, `no_legal_candidate`, `writer_family`, `missing_security_review`), or should `src/workro/cli.py` / `src/workro/route.py` be added to the allowed files list so `workro route` emits `three_reviewer_families_unavailable`?
