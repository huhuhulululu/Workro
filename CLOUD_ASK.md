# Blocking conflict: required test expectations live outside `Allowed files`

Implementing Goal 1 + the Round 1 rejection fix (any subscription account with `state == "unknown"` counts as unavailable for `may_choose_paid`, regardless of window numbers, including numeric windows in B6 and passed `reset_at` in B7) directly conflicts with existing assertions in files marked `Companion tests unchanged` and excluded from `Allowed files`.

## 1. Hard blocker: `tests/test_gates.py` (outside `Allowed files`, run in A3 / verify)

- Location: `tests/test_gates.py`, `RestoredGateTests.test_negative_table`, line 185 (asserted at line 247):
  - `add("subscription unknown", may_choose_paid, paid_inputs, lambda a: a[1][0].update(state="unknown"))`
- Exact input: `paid_inputs()` loads replay fixture `R1` (`group="openai"`, `family="openai"`, `lane="codex"`), sets all five `openai` subscription members (`acct-a1`..`acct-a5`) to `state="exhausted"`, mutates `acct-a1` to `state="unknown"` (carrying `windows={"5h": 0, "7d": 0}`), keeps registered paid account `acct-paid` at `paid=True, state="enough", windows={"5h": 100, "7d": 100}`, calls `workro.route.parse_accounts` + `workro.route.may_choose_paid(...)` directly, and asserts `False`.
- Conflict: This input is an `openai` paid-fallback group where one subscription account reads `unknown` with numeric windows (`{"5h": 0, "7d": 0}`, identical in shape to B7's passed-reset account) and the other four read `exhausted`. Under Goal 1 + Round 1's rejection ("whatever window numbers it carries"), `may_choose_paid` must return `True` here.
- Neither scoping to `openai` nor keeping `tests/test_gates.py` untouched can reconcile this without adding an artificial gate bypass, which would defeat the gate check.

## 2. Scope-dependent conflict: `tests/test_route_scenarios.py` (outside `Allowed files`, companion suite)

- Location: `tests/test_route_scenarios.py`, `test_reset_at_boundaries_old_exhausted_old_balance_and_unparsable`, lines 660-721 (lines 710-718).
- Exact input: synthetic `FAM_A` (`"anthropic"`), `group="grp-a"`, `acct-sub1` (`state="exhausted"`, `windows={"5h": 0, "7d": 0}`, passed `reset_at` -> read as `unknown`), `acct-paid1` (`paid=True, state="enough", windows={"balance": 25}`). Asserts `route()` refuses `acct-paid1` with `subscription_not_exhausted`.
- Also in `tests/test_route.py` (allowed): `test_unknown_subscription_and_non_bool_paid_blocks_paid` (line 606, `openai`), `test_may_choose_paid_float_balance_acceptance_and_rejections` (line 2769, `openai`), and `test_agy_paid_bucket_isolated_by_group` (line 1927, `anthropic`).

## Questions to unblock

1. **Allowlist**: May `tests/test_gates.py` be added to `Allowed files` (and updated in `test_negative_table` line 185, e.g., replacing `"subscription unknown"` with `"subscription enough"` or moving it to a positive control)?
2. **Family scope**: Should unknown/signed-out subscription accounts count as unavailable in `may_choose_paid`:
   - **(A) Only for `openai` groups** (`groups[account.group] == ["openai"]`): `tests/test_route_scenarios.py:710-718` and `tests/test_route.py:1927` stay unchanged; only `tests/test_gates.py` needs to be added to `Allowed files`.
   - **(B) For all groups**: both `tests/test_gates.py` and `tests/test_route_scenarios.py` need to be added to `Allowed files` (and `tests/test_route.py:1927` updated too).
