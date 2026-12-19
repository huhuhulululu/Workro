# Round 5 pre-freeze investigation: anthropic seat

Subject commit: `9d28f94f050ceb803e9e99b4b655a500b45ca790` (checked: `git rev-parse HEAD` equals it).
Mode: read-only review of the code and tests. I ran no engine command, Orca command or live probe.
Placeholders: `<remote host>` is the configured remote dispatch host (placements remote-a and agy_cloud), and `local` is the workstation.

Tests I ran (each `PYTHONPATH=src nice -n 15 python3 -B -m unittest <module>`, one at a time, each under 300 s):

| Module | Result |
|---|---|
| `tests.test_s9_agy_unknown_binding` (F1, #443) | Ran 5, OK |
| `tests.test_s9_unknown_seat` (F2, #444, plus the #437 unknown path) | Ran 19, OK |
| `tests.test_s9_seat_hold` (shared seat fixtures) | Ran 8, OK |
| `tests.test_s9_confirmed_stop` (stop proof that F2 reuses) | Ran 20, OK |

---

## (1) Are F1 and F2 closed end to end?

### F1 (#443): host binding on an uncertain Agy dispatch. Verdict: closed.

**Write side** (`src/workro/remote_dispatch.py`):
- `:2920-2922`: the binding is `_host_binding(cfg["host"])` and gets the `:attempt_task` suffix when `attempt_id > 1`. It is computed before the claim row and before the dispatch script runs (`:2926-2927`), and the success path (`:2969`) uses the same value.
- `:2934-2936`: `branch_mismatch` is true only when the parser returned a branch that differs from `expected_branch`.
- `:2958-2965`: on the uncertain path, the submit row gets `reason=binding` only when `term` is truthy and there is no branch mismatch. Otherwise `reason=None`.
- `_parse_dispatch_stdout` (`:113-124`) returns `term=None` in these cases, so no binding is written for them:
  - the terminal is empty;
  - two terminal tokens conflict;
  - the terminal contains `..`;
  - the terminal fails `_TOKEN_RE`;
  - the terminal looks sensitive.
- The uncertain row stores `branch=expected_branch` (`:2959`). That is the same value the worktree record saves (`_save_remote_worktree_record`, `:2914-2917`), so the stale-handle fallback can match on branch.

**Release side:**
- `cli.py:1987-1990` → `_release_unknown_verified_stopped` (`cli.py:988-1044`) → `_release_verified_stopped` (`cli.py:905-934`) → `_confirm_and_release_worker` (`cli.py:937-986`).
- `cli.py:943-957`: an Agy submit on agy_cloud, or on remote-a while the node is unknown, goes to `verify_agy_cloud_terminal_stopped` (`exec_local.py:355-430`). That function:
  - refuses `missing_remote_host_binding` when the row has no binding (`:369-370`);
  - refuses `remote_host_changed` when the binding, with the suffix removed, differs from the current config host (`:371-372`);
  - accepts only (a) a closed terminal with a typed `exitCause`, or (b) a stale handle together with an empty, untruncated, single-host inventory of the attempt's own worktree.
- On proof, `cli.py:981-985` writes receipt `operator_stopped`, then worker_release `stopped_and_released`, then release `attempt_failed`. The host-seat projection settles on that worker_release (`host_reservations.py:1037-1042`, with `host_seat=True`).

**Tests:** `test_t1_ssh_loss_after_terminal_allows_verified_release`, `test_t2_ssh_loss_on_retry_preserves_attempt_binding`, `test_t3_empty_terminal_refuses_release_before_checking_binding`, `test_t4_success_records_host_binding` and `test_t5_previous_attempt_branch_refuses_release` all pass. The capacity side is covered by `test_f1_confirmed_release_frees_remote_inflight_capacity` and `test_f2_agy_live_or_unreadable_terminal_keeps_unknown_seat` in `test_s9_unknown_seat` (pass).

**Residue:** no new failure path. Two consequences of the design are already on the post-freeze list (PR 443 lows):
- A branch the parser rejects (`br=None`, so `branch_mismatch` is false) still gets the binding.
- A mismatching branch leaves the seat with no command that frees it. This is the same class as "ledger host seats have no expiry".

Neither meets the reopen rule:
- A binding with a rejected branch still requires a terminal stop proof against the configured host for a handle our own script printed.
- The mismatch case fails closed: the seat stays held, and no writer is wrongly released.

### F2 (#444): completed local writer whose cleanup failed. Verdict: closed.

**The rows that occur** (`exec_local_report.py:342-395`):
1. The completed receipt is appended (`:342-343`).
2. worker-release fails, then worker-stop and the release retry also fail (`:347-367`).
3. `worker_release release_failed` and `unknown_submitted` are appended together (`:369-397`).

All three rows carry node, graph, attempt, fence and `sample_ref` = dispatch id (`_build_report_event`, `:193-201`). Fence is optional there, so a fence-less legacy execution is simply not matched (fail closed).

**Node state:**
- `scheduler_runtime.py:207` ignores `unknown_submitted` once the node is `done`, so the node replays as done and not unknown.
- `load_node_state` is called with `reject_done=not args.verify_stopped` (`cli.py:1981`). With `--verify-stopped`, a done node reaches `_release_completed_cleanup` (`cli.py:1992-1993`, `:896-902`).

**Matching** (`host_reservations.py:965-1006`, `completed_worker_cleanups`):
- The key is (node, graph, attempt, fence, dispatch id), with strict-int attempt and fence greater than 0 and a valid dispatch id.
- The order is enforced as submit → done receipt (`classify_bound_receipt == "done"`) → `release_failed` → `unknown_submitted`. A new submit with the same key resets the sequence.

**Eligibility** (`dispatch.py:477-508`, `completed_local_cleanup`):
- It takes only the node's latest unknown row.
- The cleanup's receipt must equal the scheduler's completed receipt (`:484`).
- The submit must be bound to the current attempt and fence and the graph, with a valid dispatch id, and must not be an Orca remote submit (`:487-490`).
- Remote placements and non-repo lanes are refused (`:491-494`).
- A route row, if present, must say local (`:495-500`).
- An operator lane name is accepted only through a matching bound route (`:502-506`).

**Guards and proof** (`cli.py:937-941`, `:958-968`):
- The write-ahead and in-flight claim guards still run and return `node_already_done` when they refuse.
- Release goes through `confirm_orca_operator_stop` with placement `local`. Anything short of `STOP_CONFIRMED` returns `orca_worker_show_live` or the stop reason, and writes nothing.

**Write** (`cli.py:978-979`): for a done node, it appends only one `worker_release stopped_and_released` with `command=proof:orca_worker_show`. The completed receipt and the done state stay as they are.

**Projections:**
- `replay_activity` (`host_reservations.py:1009-1014`) drops only the unknown row whose cleanup is marked released, and only when the release row carries `proof:orca_worker_show` (`:1002-1005`).
- Three callers use it:
  - the host-seat and local-pool projection (`_extract_unsettled_ledger_attempts`, `:1131`; `count_local_attempts`, `:1165-1168`);
  - dispatch in-flight replay (`dispatch.py:528`);
  - status node replay (`dispatch.py:365`).
- The registry-entry evaluator (`_evaluate_entry_against_events`, `:1054-1121`) already settles at the completed receipt, so no registry entry is left behind.
- A retry is idempotent: `cleanup.released` returns 0 with no new row (`cli.py:900-901`).

**Tests:** these all pass:
- `test_t1_completed_report_releases_only_the_worker_after_confirmed_stop`
- `test_t2_completed_report_with_live_worker_keeps_seat`
- `test_t3_failed_report_keeps_existing_unknown_release_path`
- `test_t4_done_requires_trailing_unknown_for_the_same_dispatch`
- `test_t5_completed_cleanup_retry_uses_durable_proof`
- `test_t6_confirmed_cleanup_preserves_completion_in_all_projections` (host seat, in-flight, local pool and status)
- `test_t7_completed_cleanup_requires_order_identity_and_local_orca`
- `test_completed_cleanup_preserves_claim_guards`
- `test_completed_cleanup_requires_a_matching_verified_release`

**Residue:** no new failure path. Known items (PR 444 lows and G-1 inherited) are already on the list and are not repeated:
- No test turns red if the checks at `dispatch.py:483`/`487` are removed.
- The checks at `host_reservations.py:991`/`1002` are untested.
- Reject-then-completed shows `idle` in status.
- A reporter crash between the completed receipt (`exec_local_report.py:343`) and the cleanup rows frees the seat before cleanup.

One related case I checked: an empty-diff "completed" report is rewritten to a failed receipt (`exec_local.py:951-961`), so it follows the existing failed-unknown path (t3), not F2. That is consistent.

---

## (2) New pre-freeze items

**None.** I found no new defect with a reachable failure path that meets the reopen rule (product delivery blocked, a real security defect, or a supplier breaking change) or that would block freeze.

I examined these areas and found nothing new beyond the post-freeze list:
- the `reject_done` change for `release --verify-stopped` (`cli.py:1981`). A done node without a matching cleanup returns `node_already_done`, as before;
- the `_stopped_base_fields` argument change from `entry` to `state` (`cli.py:884-893`). It is equivalent, because attempt and fence are checked equal first (`cli.py:910-912`);
- whether some other writer could forge a `proof:orca_worker_show` release for the same key. Every writer of that command goes through `STOP_CONFIRMED` in `_confirm_and_release_worker`;
- registry versus ledger seat projections for the F2 sequence;
- the Agy branch-mismatch and stale-handle paths.

Everything else I would raise is already on the list:
- the seat with no command to free it after a branch mismatch (the no-expiry class);
- the binding written for a branch the parser rejects;
- the reporter-crash window;
- F2 test gaps.

None of these meets the reopen rule: each either fails closed (the seat stays held) or is a test or ops gap.

Count of new items: 0.

---

## Is it safe to freeze now?

**Yes.**

1. F1 and F2 are closed in code at the subject commit, and their tests pass here.
2. The live checks L2 and L4 show both stop paths, and Orca's own auto-release, freeing the seats, and both hosts hold no engine seat.
3. No new item meets the reopen rule.
4. The remaining residues fail closed (the seat is held, not wrongly released), or they are operator-doc or test gaps. Those belong on the post-freeze list.

Caveats on what this seat did not check:
- I did not re-verify live behaviour.
- I did not re-check the pending owner decision on the Orca session boundary. It is out of scope, and its consequence is already listed.
- The pending operator note for L2-R (Orca auto-release) should land with the next docs change.
