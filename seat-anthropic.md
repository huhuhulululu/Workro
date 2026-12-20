# Round 7 — anthropic seat (read-only)

Subject: frozen engine at `9bb0a45f1c8a8ea2d231583acd228540f06d40a5` (F1 = PR #446 merged on top of round-6 base `9ff5a247`).
Checkout confirmed: `git rev-parse HEAD` = `9bb0a45f1c8a8ea2d231583acd228540f06d40a5`. No engine runs, dispatches, probes, Orca or workro commands against live state were started. Placeholders: `<remote-host>`, `<workstation>`.

## (1) F1 — correct and closed end to end? **Yes.**

### Single removal point
- `git grep ORCA_AGENT_SESSION -- . ':!tests'` finds only `src/workro/cli.py:126` (the preflight name tuple, read-only) and `src/workro/orca_remote.py:738-739` (the two `pop` calls). No shell wrapper, `env -u` or `unset` remains in the repo.
- `orca_remote.run_worker_cleanup` (`src/workro/orca_remote.py:716-746`):
  - It accepts only `worker-stop` and `worker-release` (`:722-723`, otherwise `unsupported_cleanup_verb`).
  - It checks authorization through `cleanup_submit` (`:686-713`). The check needs exactly one `submit` row with the same graph, node, attempt, fence and `sample_ref` (`:695-701`). That row must be open (`status submitted`) and have int attempt and fence, `placement == remote-a` and a supported agent (`:703-706`). No newer scheduler claim (heartbeat and write-ahead excluded) may exist for another graph, attempt or fence (`:707-712`). Any failure returns `dispatch_not_in_ledger`.
  - It requires a recorded environment equal to the configured one (`:727-731`).
  - It builds the argv itself from the recorded `sample_ref` (`:732-736`).
  - Only after that does it copy the env (`child_env = dict(env)`) and pop both variables on the copy (`:737-739`). So the caller's env is never changed.
  - Spawn exceptions become fixed reasons (`timeout`, `exec_error`, `runner_error`, `:740-746`). No runner output is returned.

### Callers, all bound to the recorded dispatch
| Caller | Code | Binding | On refusal |
|---|---|---|---|
| `workro stop` (remote branch) | `cli.py:1155-1166`; `_resolve_stop_worker_cmd` now returns the recorded-env config, not an argv (`cli.py:1049-1063`) | graph = context `task_id`, attempt/fence from replayed state, events read under the ledger lock (`cli.py:1088-1093`) | returns `{"stopped": false, reason}` with no ledger write (`cli.py:1161-1162`) |
| collect release (writer and review) | `remote_dispatch.py:2541-2590` → `run_worker_cleanup` at `:2570-2574`; extra pre-check `cleanup_submit(...) is not sub_ev` at `:2723-2726` | execution identity; `dispatch_id != execution.dispatch_id` or a non-remote placement is refused before any spawn (`:2567-2568`) | `record_orca_cleanup_refusal` writes a `worker_release` row (`release_failed`, `release_pending`) (`:2577-2579`, `:1500-1513`), and the receipt is withheld (`:2894-2901`) |
| review-leg release / stop (deadline driver) | `accept_policy.py:563-613` | caller-supplied history, node and attempt; the live ledger must contain `sub_ev` (`:564-568`); config gate (`:569-570`) | `ReviewLegCollection.wait_remote` records a refusal for any reason outside `_REVIEW_DEAD_REASONS` and does not reroute (`accept_policy.py:903-905`). The seat stays held through `has_pending_orca_release` (`remote_dispatch.py:1483-1496`) |

### Every other Orca call keeps its base environment
- Remote `worker-start` (`remote_dispatch.py:2180`) and `worker-show` in collect (`:2794`) use `_spawn_orca_subprocess` with `env=None`, which gives `_scrubbed_worker_env()` as before (`:1707-1711`).
- The review-leg `worker-show` uses the caller's `env` unchanged (`accept_policy.py:633`).
- The stop-proof calls (`worker-show`, `worker-list`, `task-update`, `task-list`) keep the caller env or the scrubbed env (`exec_local_support.py:896, 1157, 1392, 1554`).
- Local stop/release (`cli.py:1164`, `exec_local_report.py:348-354`) keeps the scrubbed env.

### Nothing new logged or written beyond the approved refusal row
- The only new ledger writer is `record_orca_cleanup_refusal` (`remote_dispatch.py:1500-1513`). It writes a single `worker_release` row (`release_failed`, `release_pending`) whose reason is one of the fixed strings. This is the approved "refusals recorded as a release_failed worker_release row so the seat stays held".
- `workro stop` writes nothing on refusal.
- No runner stdout or stderr reaches the ledger or the payload (test `test_t7_collect_keeps_runner_diagnostics_private`).

### Nested locking
- `record_orca_cleanup_refusal` takes `ledger.exclusive_lock()` while collect already holds it.
- This is safe because the lock is re-entrant: an `RLock` plus a depth-counted flock (`ledger.py:624`, `:630-654`).

### Tests run
Each run was one at a time, under `nice -n 15`, with `PYTHONPATH=src python3 -B -m unittest <module>`:

| Module | Result |
|---|---|
| `tests.test_s9_session_boundary` | 39 tests OK (0.26 s). Includes T1–T7: `test_t1_workro_stop`, `test_t2_collect_release`, `test_t2_review_release`, `test_t2_review_deadline_stop`, the `test_t3_*` refusals (wrong node, graph, attempt, fence, status, verb, dispatch; duplicate; local or detached submit; env changed), `test_t3a_stop_refusal_writes_nothing`, `test_t3c_collect_release_gate_refuses_then_recovers`, `test_t4_either_key_alone`, `test_t5_show_list_and_task_update_keep_base_env`, `test_t5_worker_start_keeps_scrubbed_env`, `test_t5_local_*`, `test_t6_bound_rows_without_session_variables`, `test_t7_*` |
| `tests.test_s9_review_leg_deadline` | 18 OK |
| `tests.test_orca_remote` | 17 OK |
| `tests.test_s9_stop_verb` | 16 OK |
| `tests.test_s9_confirmed_stop` | 20 OK |
| `tests.test_s9_release_settled` | 7 OK |
| `tests.test_s9_collect_deadline` | 16 OK |

### Live evidence (given in the task, consistent with the code above)
- L5: the stop branch reached `run_worker_cleanup`, and `_confirm_and_release_worker` confirmed the stop.
- L6: collect failed, then `_release_orca_worker` wrote the receipt and the `worker_release` (released, exit 0) and `attempt_failed` rows atomically (`remote_dispatch.py:2587-2590`).

### Not exercised live
- The refusal paths (`dispatch_not_in_ledger`, `orca_environment_changed`) are unit-tested only.
- So are the review-leg deadline stop and release on the remote host.

### Gaps already on the post-freeze list (not re-reported)
- The release now runs inside the ledger lock.
- The C2 refusal row lacks identity when the attempt does not match, and the built receipt is dropped.
- Unbound legacy submits append a refusal row on every collect.
- The C3/C4 graph and fence come from `sub_ev` itself.

### Failure path
None found that produces a wrong result inside F1's scope. Every refusal fails closed: the seat stays held and no Orca call is made.

## (2) New items

There is no reopen item. One post-freeze item:

1. **Post-freeze (low): the preflight requires a variable the engine never forwards to Orca.**
   - `cli.py:185` refuses a run with `orca_session_env_missing` unless both `ORCA_AGENT_SESSION_ID` and `ORCA_AGENT_SESSION_SPAWN_TOKEN` are set.
   - `_scrubbed_worker_env()` (`exec_local_support.py:84-93`, regex `exec_local_model.py:131-133`) matches `_TOKEN$`. It therefore removes `ORCA_AGENT_SESSION_SPAWN_TOKEN` from every scrubbed-env Orca call, including remote `worker-start` (`remote_dispatch.py:2180`). I checked the regex directly: SPAWN_TOKEN matches and SESSION_ID does not.
   - Failure path: an operator whose environment has `ORCA_AGENT_SESSION_ID` but not the spawn token gets the run refused before any state write. The engine would never have forwarded that token anyway.
   - The other side of the same mismatch: for scrubbed-env callers, the `pop("ORCA_AGENT_SESSION_SPAWN_TOKEN")` at `orca_remote.py:739` is a no-op. In practice only the review-leg caller passes an unscrubbed env.
   - L5/L6 show that live dispatch and cleanup work as configured, so nothing is broken today. The issue is the preflight and docs describing a dependency the engine does not have.
   - Why it is not a reopen: delivery is not blocked (operators set both variables), there is no security defect (the token is withheld, which is the safe direction), and no supplier has changed anything.

**Count of new items: 1 (post-freeze), 0 reopen.**

## Should the engine stay frozen? **Yes.**

- F1 is bound as approved, fails closed and is confined to the stop and release paths of recorded remote dispatches. It passes its 39 targeted tests and the 94 adjacent stop, collect and review tests I ran, and the live checks L5 and L6 confirm it.
- I found no finding that blocks product delivery, is a real security defect, or comes from a supplier breaking change.
- The one new item and all known residues belong on the post-freeze list.
