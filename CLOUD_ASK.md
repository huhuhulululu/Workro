# CLOUD_ASK: s9paid2-1-impl (attempt 1)

## The conflict

Finding F1 requires `route.parse_accounts` itself to drop a failed row on its own and keep the readings of
every other group. The required test appends one bad row (`acct-x1`, group `Gemini Models`, windows
`{"5h": "bad", "7d": 40}`) to the SUMMARY_B readings and still expects eight readings, not `None`.

The goal also says every existing test in the verify list stays unchanged and passes. Several of those tests
assert the opposite for the same shape of input: one bad row in a configured group that has no paid
account, next to a valid row of another group, makes `parse_accounts` return `None`. For example:

- `tests/test_s9_parse_accounts_live.py:121` `test_non_none_optional_value_must_be_valid`:
  `_parse([_codex(), _sub("acct-g1", "grok", "xai", {"5h": bad, "7d": 60})])` is expected to be `None`.
  `xai` is a configured group with no paid account, and the codex row in `openai` is valid.
- The same file at lines 116, 126, 129-130, 133-134, 140-143, 148-166, 177-191, 205-230.
- `tests/test_route.py:2739` `test_parse_accounts_accepts_nonneg_finite_balances_and_rejects_invalid`
  (a bad paid balance row means `parse_accounts` returns `None`).
- `tests/test_route.py:354` `test_agy_bucket_paid_mismatch_bool_and_integer_is_invalid`.

I implemented F1 and F2 on top of the round 1 diff:

- `partition_accounts` no longer drops paid rows with `group_fail_closed`.
- `route` refuses paid for groups that have a dropped row or an unknown reading, through `paid_readings` only.
- `parse_accounts` returns the kept rows.

With those changes, 42 existing subtests in `tests.test_route` and `tests.test_s9_parse_accounts_live` fail.
I found no principled rule that tells the F1 case apart from `test_s9_parse_accounts_live.py:121`. Both have
a bad window value in a configured non-paid group, and every other row is valid.

## Question

Which should win?

1. **F1 wins.** `parse_accounts` drops rows one by one. The listed assertions in
   `tests/test_s9_parse_accounts_live.py` and `tests/test_route.py` that expect `None` are updated, for
   example to check the row is dropped via `partition_accounts`. Those test files would then need to be
   added to the allowed file list.
2. **Existing tests win.** `parse_accounts` keeps the round 1 contract (unmapped rows drop on their own, while
   a bad row of a configured group returns `None`). F1 is then satisfied only through `partition_accounts`
   and `route`, and F1's test is restated against `partition_accounts`.

F2 does not conflict. `partition_accounts` keeps acct-b1 and acct-b2, dropping only acct-o2 on SUMMARY_C.
`route` still refuses paid for group `openai` with `subscription_not_exhausted`. No result keys or excluded
rows are added. That part is ready once the question above is settled.
