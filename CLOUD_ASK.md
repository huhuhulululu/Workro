# s9rload2-1-impl attempt 2: blocked, a decision is needed

Base 596e628 (attempt 1). Four of the review findings cannot be fixed using only the allowed
files (route.py, readings.py, schema.py, tests/test_s9_remote_load_route.py, config/limits.json,
config/lanes.json) while the listed acceptance commands still pass. No code was changed.

## 1. Treating an absent reading as missing breaks required suites
Finding: "an absent load reading fails closed".
Measured: in `remote_host_load_blocked`, I treated a snapshot with no `remote_load` as missing.
That gave 72 failures and 3 errors in tests.test_route, test_route_scenarios, test_remote_review,
test_lane_caps, test_m2_routing_fixtures and others in the acceptance list. Their fixture
snapshots route to remote-a or agy_cloud lanes and carry no `remote_load`. Examples:
`RouteBoundaryTest.test_remote_a_orca_allows_codex_and_grok_only_with_valid_config` and
`ReviewPlacementDeliveryTest.test_c_review_with_only_cloud_ratings_and_no_local_lane_selects_agy_cloud`.

## 2. Lanes without exec_host fail closed: same conflict
Finding: a lane with neither `exec_host` nor a known off-host placement must be excluded.
Fixture lanes in those same suites (built inline, not from config/lanes.json) use remote-a,
agy_cloud and vm_pro placements without `exec_host`. Excluding them breaks the same tests. vm_pro
is not in the off-host list, so shipped VM lanes would also need an `exec_host` value.

## 3. E2E suites read the live host through the ssh stub
Finding: tests.test_workro_run and tests.test_workro_run_datalevel.
`tests/_helpers_cli_run.py` `SSH_STUB` runs the remote command locally. Any load read over ssh
therefore sees the test machine: always missing on macOS, and live load on Linux. The fix belongs
in the stub (answer the load read with a fixed value) or in those suites' config. Both are outside
the allowed files.

## 4. The driver does not wait on this exclusion
Finding: "the driver uses its existing capacity wait".
`bin/workro-run` `run_json` (line 50) waits on `no_legal_candidate` only when an excluded reason
is `plane_inflight_cap`, `lane_inflight_cap` or `workro_inflight_cap`. A new named reason
(`remote_host_load`) is not waited on. The goal requires a new reason name and forbids a new
waiting mechanism. Satisfying both needs a one-term change in `bin/workro-run`. That file is
outside the allowed list, as is `src/workro/dispatch.py` for the all_lanes_failed rewrite.

## Fixable inside the allowed files (not started)
- `_route_vm_accept`: validate `parse_remote_load_limits`, and gate VM lanes whose `exec_host`
  is the remote host.
- Fall back to the configured state directory for the cache when `WORKRO_STATE_DIR` is unset.
- Catch `OverflowError` on huge integers in `parse_remote_load_limits` (finite check).
- Add `exec_host` to the shipped remote-a and agy_cloud rows in config/lanes.json.

## Question
Which of these do you want?
A. Widen the allowed files to the existing suites and fixtures listed in 1 to 4, plus
   `tests/_helpers_cli_run.py` and `bin/workro-run` (one added reason in the wait test). Then
   fail closed on an absent reading or an absent `exec_host`, with fixtures updated.
B. Keep the allowed files. Accept that an absent `remote_load` (no remote dispatch config) is not
   gated, and that lanes without `exec_host` fall back to placement-based scope. Accept a driver
   that does not wait on `remote_host_load`. Do only the in-scope fixes above.
C. Something else: say which.
