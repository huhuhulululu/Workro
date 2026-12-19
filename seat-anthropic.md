# Round 4 pre-freeze investigation — anthropic seat

Subject: `huhuhulululu/Workro` at `6ee368d3c7510cdd0b484c4b774273ca051c24f0` (checked out; `git rev-parse HEAD` matches).
Read-only seat. Tests were run one module at a time, under `nice -n 15`, each under 300 s. No engine runs, dispatches, probes, workers or orca/workro commands were run against live state.

## Tests run (at 6ee368d3)

| Module | Result |
|---|---|
| `tests.test_s9_unknown_seat` (F1) | 10 tests, OK |
| `tests.test_s9_g1_push` (F3) | 5 tests: 4 OK, 1 FAIL (`test_resume_with_read_only_publish_lock_stops_until_writable`). The failure is caused by the container, not the product: the seat runs as uid 0, so `chmod 0400` on the clean-repo lock does not stop root from writing, and the publish succeeds (`0 != 1`). See note N1. |
| `tests.test_s9_stop_identity` (F4/F5) | 30 tests, OK |
| `tests.test_s9_stop_successor` (F4 regression) | 28 tests, OK |

F2 was not checked. I found no reason to.

---

## (1) Are F1, F3, F4 and F5 closed end to end at 6ee368d3?

### F1 (#437): unknown_submitted with a dispatch id is cleared by `release --verify-stopped`. **Closed.**

Evidence:
- Entry point. `src/workro/cli.py:1963-1971`: when `load_node_state` returns `unknown_submitted`, `--verify-stopped` goes to `_release_unknown_verified_stopped` (`cli.py:966-1025`). That function requires the latest `unknown_submitted` row at the current fence to carry a non-empty `sample_ref` with a matching attempt and graph (`cli.py:980-993`). Without a dispatch id the row stays refused (test `test_u6_unknown_without_dispatch_id_stays_refused`, OK).
- Proof. The function delegates to `_release_verified_stopped` (`cli.py:896-963`). For an agy origin (agy_cloud, or the agy writer on the remote placement, `cli.py:925-937`) it uses `verify_agy_cloud_terminal_stopped`. Otherwise it uses `confirm_orca_operator_stop` (`cli.py:942-951`). Only a positive proof writes the receipt, the `worker_release stopped_and_released` row and the `release attempt_failed` row (`cli.py:955-961`).
- Real unknown rows carry the dispatch id. Every `unknown_submitted` writer in the remote collect path builds the row through `_event(rec, …)`, which sets `sample_ref=rec.dispatch_id` (`remote_dispatch.py:1424`, used at `2788`, `2792`, `2812`). So the collect-timeout, poll-unknown and commit-not-found cases are all reachable in real runs, not only in tests.
- Occupancy. Host seats come from `_extract_unsettled_ledger_attempts(…, host_seats=True)` (`host_reservations.py:1100`). That path settles on `worker_release stopped_and_released` (`host_reservations.py:977-981`). The reservation-pool path settles on failed receipt plus `worker_release` (`host_reservations.py:1034`). Both are satisfied by the three rows.
- In-flight accounting. `_resolve_inflight_entries` drops the unknown node when the bound `release attempt_failed` row arrives (`dispatch.py:519-521`), and `replay_ledger_nodes` clears `unknown_submitted` (`dispatch.py:375-379`). `_count_ledger_submitted_unsettled` (`exec_local_config.py:395-449`) still counts every unknown row forever, but nothing calls it (grep finds no callers), so it is dead code and has no effect.
- Interrupted release. `cli.py:1000-1011` appends the missing `release` row when `worker_release` is already present (test `test_f3_retry_completes_interrupted_verified_release`, OK). Tests `test_f1_confirmed_release_frees_remote_inflight_capacity` (status `--planes` remote 1 → 0) and `test_f2_agy_live_or_unreadable_terminal_keeps_unknown_seat` also pass.

Residuals are all already on the post-freeze list: the hardcoded `remote-a` at `cli.py:928`, the receipt-only interruption, the node staying `unknown_submitted` in the scheduler replay (`dispatch.py:186`), and G2 (a live unknown needs native Orca stop commands first, because `workro stop` refuses `unknown_submitted` at `cli.py:1078-1079`).

### F3 (#440): publish the rejected local tip before a non-local rework. **Closed. One fail-closed edge is noted below; it is post-freeze.**

Evidence:
- Call site. `src/workro/slot_hold.py:366-369`: after routing and before writing the spec and dispatching, `reworking and placement != "local"` calls `publish_rework()`. The call sits inside the route/dispatch retry loop, so a capacity reroute to a different placement publishes again before that dispatch.
- Target from the ledger. `slot_hold.local_rework_publication` (`slot_hold.py:215-269`) re-reads `history.read_events()` on every call, so it also works on resume. It finds the last `review_rework` rejection, the bound submit and route, and the receipt. It returns `None` when the previous writer was not local, and it raises `ReviewRejected` on missing or disagreeing metadata.
- Errors. `bin/workro-run:215-227` wraps `publish_writer_for_review` (`accept_policy.py:351-391`). Both `ReviewRejected` and any `OSError` become a named `rework local writer publish failed: …` stop, and nothing is dispatched. The push is non-force (`accept_policy.py:386`).
- Tests. T1 (published before a non-local rework dispatch), T2 (resume after a kill: no force push, one dispatch), T3 (publish failure: no round-2 dispatch) and T4 (local rework or remote round 1: no publish) all pass. The `OSError` test fails here only because the seat runs as root (N1). T3 covers the same stop branch through a refused push.

Edge (post-freeze, fail-closed). Publishing needs the round-1 local worktree to still exist with `HEAD == tip` (`accept_policy.py:362-364`).
- Failure path: the round-1 local worktree is removed or moved between the reject and the rework, for example by an Orca or operator cleanup → every resume stops with `rework local writer publish failed: local writer HEAD does not match the receipt` → the run cannot move to a non-local rework.
- The engine has no worktree-removal path (grep finds none), so this needs outside action. The workaround is to route the rework to a local placement. No wrong merge and no lost seat result.

### F4 (#441): sparse rows are resolved by worker-show before a stop is confirmed. **Closed.**

Evidence (all in `src/workro/exec_local_support.py`):
- Ordering read 1 → lookups → read 2, plus a third read only when read 2 caused new lookups: `1573-1615`. The break at `1613-1614` fires only when no new worker-show ran in that read. On the final read, uncached rows return `lookup_budget_exceeded` (`1452-1453`), which is the known low.
- Blocking. Unreleased rows are collected at `1593-1594`, and released rows are excluded. A visible task, handle or worktree match blocks (`1600-1601`). A row with no dispatch id blocks (`1602-1603`). A sparse row is looked up, and a verified identity that does not match is skipped; one that matches blocks (`1604-1610`).
- Answers that block: failed calls (`_orca_json_call`, `1000-1010`); cached, partial or nested `server_record` answers (`_identity_result`, `1226-1249`); `_shown_identity` rejecting a `server_record` or an inconsistent task, handle or worktree (`1281-1300`).
- Budget. 400 worker-show calls and 90 s (`954-955`, `1380-1393`). The deadline is checked again after each read (`1611-1612`).
- Cache. Stored in `<state_dir>/orca-stop-identities.json` (`1359`, `1361-1369`).

The live check (three local seats freed on a run of about 1100 rows, 56 s each) agrees with this. 30 identity tests and 28 successor tests pass.

### F5 (#442): server_record rows are read in their destination environment. **Closed.**

Evidence (all in `src/workro/exec_local_support.py`):
- `_origin_entry` (`1303-1318`) turns a top-level `server_record` with `result.server.environmentId` into a binding `{taskId, runId, environmentId}`. It rejects a destination equal to the reading environment.
- `resolve` (`1438-1468`) re-checks the binding on every snapshot, cache hits included: the run id must equal the listed run, and the row's task id must agree. `_destination_identity` (`1406-1436`) then runs worker-show in the destination environment. The dispatch id and the **origin** task id must match. The destination handle and worktree come from `_shown_identity`. The result is cached as binding plus `handle`/`worktreeId`.
- The cache is keyed by `[reading environment][dispatch id]` (`1371-1374`, `1442`). The loader (`1321-1349`) keeps only well-formed entries whose destination differs from the reading environment. A failed cache write is ignored, and the in-memory entry is still used for the call (`1376-1378`).
- The successor case I tried (stopped D1, plus `worker-start --task <D1 task> --retry-of D1 --on <other environment>`, shown in the origin run as a sparse server_record) blocks either way. The bound origin task id equals D1's task id (`1608-1609`); if the destination lookup fails, the result is `identity_missing`.
- The live check (100 origin rows of remote dispatches resolved within the budget) agrees.

---

## (2) New pre-freeze items

**None.** I found no new defect at 6ee368d3 that meets the reopen rule ((a) product delivery blocked, (b) a real security defect, (c) a supplier breaking change) or that should block freeze. Everything I found is listed below, classified under the reopen rule. None of it is pre-freeze.

1. **Post-freeze (fail-closed).** F3 needs the round-1 local worktree to exist. File and failure path are above (`accept_policy.py:362-364`, reached via `slot_hold.py:366-369`): worktree removed → `publish rework failed` on every resume. It does not meet (a): it is a named stop with no dispatch and no lost seat, and routing the rework locally gets around it.
2. **Post-freeze; it makes the known "stop identity lookup latency" low worse, but is not a new defect.**
   - The identity cache lives in each run's state directory (`exec_local_support.py:1359`). All engine dispatches share one Orca origin run (known s9stopx fact). So each new Workro run's first stop must look up every sparse row in the shared run again: about 1 call per local sparse row and about 2 per remote one. That was about 347 calls in the 56 s live case, close to the 400-call and 90 s budget.
   - Failure path: the shared origin run grows past the budget → the first `workro stop` in a fresh run returns `orca_worker_list_identity_lookup_budget_exceeded` → the seat stays held until the stop is retried.
   - It still converges. Each retry continues from the cache, and with a full cache the deadline is never started (`1383-1385`). This is the fail-safe direction, so it does not meet the reopen rule. Rotating the Orca run or sharing the cache across runs would remove it.
3. **Post-freeze (test hygiene).** N1: `tests/test_s9_g1_push.py:677-691` assumes `chmod 0400` blocks writes, which fails when the suite runs as root. This is not a product defect.
4. **Dead code, no impact.** `exec_local_config._count_ledger_submitted_unsettled` (`exec_local_config.py:395-449`) never subtracts released unknown rows, but nothing calls it. Delete it or align it post-freeze, so that no future caller reintroduces a permanent in-flight count.

**Expected L2 outcome (prediction from code, not yet observed):**
- After the 5400 s collect deadline, collect writes `unknown_submitted` with reason `collect_timeout` and `sample_ref` set (`remote_dispatch.py:2788`). The host seat stays held.
- `workro stop` refuses it with `unknown_submitted` (`cli.py:1078-1079`). `release --verify-stopped` returns `orca_worker_show_live` while the writer sleeps.
- After a native Orca stop of the worker and its task (known G2), `release --verify-stopped` should free the seat through F1. The node then cannot be reclaimed in that run (known low, `dispatch.py:186`).
- If L2 shows anything else, for example a seat freed while the writer is still alive, that would be a pre-freeze finding. The code I read does not allow it.

## Is it safe to freeze now?

**Yes, conditional on L2 matching the prediction above.**
- F1, F3, F4 and F5 are closed in code and tests at 6ee368d3, and the live remote and local stop checks and the L1 rerun confirm the stop paths.
- Every residual I found fails closed (a seat is held or a run stops with a named reason). None of them blocks delivery without a documented workaround, is a security defect, or comes from a supplier change.
- The one open live fact is L2. If L2 ends with the seat held until a native stop followed by `release --verify-stopped`, freeze. If L2 shows a seat released while the writer is still running, do not freeze until that is fixed.

## Verification gaps

- F2 was not examined.
- F3's `OSError` test could not be confirmed under a non-root uid in this container.
- No live state was touched. Claims about Orca response shapes for server_record rows rest on the tests and the live checks given in the task, not on my own live reads.
