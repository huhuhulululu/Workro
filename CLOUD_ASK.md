# Question: may this order also change `src/workro/dispatch.py`?

The goal cannot be reached with `bin/workro-run` and the two test files alone. No code was changed.

## What blocks it

A retry of the same dispatch command is refused by the engine after the first refusal:

1. The first dispatch answers `backpressure` / `submitted: false` and appends a receipt with
   state `before_submit_point` and reason `before_submit_point:<reason>`.
2. `dispatch.failed_lanes` counts that receipt as a failure of the lane. Only the reasons in
   `_NOT_LANE_FAILURE_REASONS` are exempt. `pool_cap_reached` is there; the five reasons of this order are not.
3. The second dispatch answers `lane_already_failed` with failure class `pre_submit_failure`.
   `route` then answers `all_lanes_failed` when there is no other lane.

So a wait in `run_json` would pause once for 10 seconds and then leave the lane: the run moves to another
route or ends with another reason. The order asks for the same route and the last reason.
Acceptance A and B would still pass, because the fake CLI has no lane check. They would hide this.

## How it was checked

The real `dispatch` and `route` commands were run in the `CliFlowMixin` fixture: one refusal, then room again.

| Reason of the first refusal | Second dispatch today | Second dispatch with the change below |
| --- | --- | --- |
| `pool_cap_reached` | submitted | submitted |
| `external_procs_saturated` | `lane_already_failed` | submitted |
| `active_workers_saturated` | `lane_already_failed` | submitted |
| `local_saturated` | `lane_already_failed` | submitted |
| `local_saturation_unknown` | `lane_already_failed` | submitted |
| `reservation_lock_timeout` | `lane_already_failed` | submitted |

The change was tried in memory only. The existing test suites were not run with it.

## Decision needed

1. **Recommended:** add `src/workro/dispatch.py` to the allowed files. The change there adds the five reasons,
   plain and with the `before_submit_point:` prefix, to `_NOT_LANE_FAILURE_REASONS`. The wait in
   `bin/workro-run` follows as ordered, with one more test that uses the real dispatch.
   Side effect: a later resume of a run that already ended this way also finds its lane usable again.
   The order lists that resume as out of scope, so please confirm that this is acceptable.
2. Put the lane change in a separate order that lands first, then run this order again on the new base.
3. Deliver only the driver part now, knowing that it has no useful effect until the lane change lands.
