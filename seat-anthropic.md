# Round 6: anthropic seat answer

Subject: commit `9ff5a2478eabb00d8e2c5ae9cd388d0df98ed5a3` (F1, PR #445, on top of #444 at `9d28f94f`). This was a read-only review. I started no engine runs, workro commands or Orca calls against live state.

## (1) F1: is it closed end to end at 9ff5a247?

**Yes.** The code, the tests and the leftover raw readers below support this.

### What the predicate does

- `src/workro/host_reservations.py:965-1006`: `completed_worker_cleanups` marks an `unknown_submitted` row as a cleanup only when the ledger holds, for the same key (node, graph, attempt, fence, dispatch id), this sequence in order:
  1. an open submit,
  2. a bound receipt classified `done`,
  3. a `worker_release` with status `release_failed`,
  4. then the unknown row.

  The cleanup counts as `released` only after a later `worker_release` with status `stopped_and_released` and `command == "proof:orca_worker_show"`.
- `host_reservations.py:1009-1023`: `is_settled_cleanup` and `replay_activity(start=...)` work on full-ledger offsets. They compute the index on the whole snapshot and then enumerate the suffix from `start`, so replaying a suffix cannot hit the wrong offset.
- `host_reservations.py:1026-1031`: `unknown_submitted_nodes` builds the node set from `replay_activity`.
- Only one place writes the proof row: `cli.py:976-980` (`_confirm_and_release_worker`). It writes it only after `confirm_orca_operator_stop` returns `STOP_CONFIRMED` (`cli.py:956-969`).
  - On the `state["done"]` branch it appends only that `worker_release` (`cli.py:981-982`).
  - It is reached for a completed local writer through `_release_completed_cleanup`, `dispatch.completed_local_cleanup` (`cli.py:897-903`, `dispatch.py:477-509`). That path requires a local, non-Orca-remote placement and a receipt equal to the scheduler's current completed receipt.

### Every reader named in the task now uses the shared predicate

| Reader | Location |
|---|---|
| delivery accept, `find_bound_submit_and_receipt` | `dispatch.py:222` (`replay_activity(events, start=sub_idx+1)`) |
| `latest_node` | `dispatch.py:1592-1595` |
| `replay_ledger_nodes` (status, writer receipt lookup) | `dispatch.py:365` |
| `_resolve_inflight_entries` | `dispatch.py:528` |
| workro-run node driver | `slot_hold.py:298` |
| `_check_ledger_dispatch_allowed` | `exec_local_config.py:471-475` |
| `replay_lineage` | `scheduler_graph.py:596-601` (generator input is materialised first) |
| `_bound_writer_completed_pair` | `exec_local_support.py:747` |
| `load_submitted_remote_execution` | `remote_dispatch.py:3201, 3212` |
| `has_pending_orca_release` | `remote_dispatch.py:1472` |
| `_collect_unsettled_released_orca_events` | `remote_dispatch.py:1512-1515` |
| `_is_operator_stopped_review_receipt` | `cli.py:1185` |
| collect retryability guard | `cli.py:2220` |
| host seat occupancy | `host_reservations.py:1148` |

`load_node_state` (`dispatch.py:185`) reads the scheduler replay. That replay ignores an `unknown_submitted` row once the node is `done` (`scheduler_runtime.py:207`: `etype == "unknown_submitted" and not st["done"]`). So the completed-then-cleanup-failed node is not blocked there either.

### The other raw `unknown_submitted` readers are not on the F1 path

I checked each one against the F1 state (a completed local writer, a failed cleanup, a verified stop):

- `remote_dispatch.py:1573` (`_submit_state`) and `remote_dispatch.py:475` (`latest_ask_lines`) scan only rows after the latest matching submit. After a rework to a remote placement, the old cleanup row sits before the new submit. `latest_ask_lines` only returns asks for an exit-20 receipt.
- `cursor_cloud.py:984` is claude_cloud only. `exec_local.py:435-460` covers only the `worker_start_timeout` unknown on a not-done state.
- `dispatch.py:1803` is the VM verification-handover guard, and it also fires on any plain submit.
- `exec_local_config.py:396-450` (`_count_ledger_submitted_unsettled`) has no production caller; tests reference it only.
- `plane_status.py:71-84`: see L-1 below (low, post-freeze, self-expiring).

### Tests run at 9ff5a247

Each command ran under `nice -n 15`, one at a time:

- `PYTHONPATH=src nice -n 15 python3 -B -m unittest tests.test_s9_cleanup_readers`: **Ran 20 tests, OK**.
  - Positive tests t1-t6a: accept, latest_node, driver resume, dispatch allowed, high-risk review family exclusion, writer tip, remote rework matching a fresh remote attempt.
  - Unverified-proof negatives t7-t12, both local and remote groups.
  - t12a: a later unknown at a colliding slice offset still blocks.
  - t13: an ordinary unknown still blocks every reader.
  - All 20 test names are distinct within the one class (`CleanupReaderTests`), so no test is shadowed.
- `PYTHONPATH=src nice -n 15 python3 -B -m unittest tests.test_s9_unknown_seat`: **Ran 19 tests, OK** (the #444 release path that F1 builds on).

### Residue

The only residue is the R5-G1 notes already on the post-freeze list. Note (1) is that remote-a rows reach the same predicate and are also followed by an `operator_stopped` / `attempt_failed` pair. That pair makes readers see a failed attempt, which is the fail-safe direction. No path lets the predicate hide an unknown row that lacks a `STOP_CONFIRMED` proof written by `cli.py:976-980`.

## (2) New pre-freeze items

**None.**

I found one new low observation. It does not meet the reopen rule.

### L-1 (post-freeze, low, self-expiring)

`plane_status.lane_limits` (`plane_status.py:71-84`) still reads every raw `unknown_submitted` row, including a settled cleanup row.

- **Failure path:** a lane still inside its 24 h trial window (`TRIAL_SECONDS`) runs a local writer that completes, whose cleanup fails, and which `release --verify-stopped` then settles. The settled cleanup row still counts as a trial failure. `dispatch_block` (`plane_status.py:121-126`) then returns `lane_cooldown` for that lane for `COOLDOWN_SECONDS` (1 h).
- **Effect:** at most a one-hour delay on one lane during its trial period, in the fail-closed direction.
- **Why it is post-freeze:**
  - F1's purpose (accept, resume, review, rework to remote) still works.
  - A rework to a remote placement uses a different lane.
  - The cooldown expires by itself.
  - It is not a security defect, not a supplier change, and it does not block delivery.
- **Fix later:** iterate `host_reservations.replay_activity(events)` in `lane_limits`.

## Is it safe to freeze now?

**Yes.**

- F1 is closed in code at every reader named in the task. The readers that still look at raw rows are either off the F1 path or fail closed.
- The targeted test modules pass (20 and 19 tests).
- This seat found no new defect that meets the reopen rule:
  - (a) product delivery blocked
  - (b) a real security defect
  - (c) a supplier breaking change
- The live L2 and L4 results show that remote seats free themselves through Orca auto-release.
- The open owner decision on the remote session boundary is outside this investigation, and its known consequence is already on the post-freeze list.

**Verification gaps:**
- I did not run the full suite (by rule).
- I made no live check of the F1 path. Its evidence is code reading plus the synthetic unit tests above.
