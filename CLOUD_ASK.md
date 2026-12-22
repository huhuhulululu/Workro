# CLOUD_ASK: Companion test files outside the Allowed files list block Item 358 step A2

Base commit verified: `5a85ea2613493ffa000007e4e0b46e2ce041a7cf`.
All five stated base facts were verified and match the base tree.

Per the task instructions ("The operator runs every companion module on the pushed head before review. If a result needs a file outside the allowed list, or a fact above is wrong at the base, stop and report which and why"), I am stopping before modifying code because implementing Goal 1 and Goal 2 requires updating companion test files that are currently listed under `Companion tests unchanged` and excluded from `Allowed files`.

## 1. Six companion test files broken by Goal 1 + A2 (`phi` = no-model level in `src/workro/route.py`)

Under the operator ruling ("`phi` is the no-model level; under the no-model level no model call of any kind may start: no route, ...") and Fact 1 ("`phi` today means local lanes only (`route.py` about 126, 2225-2232); no level means 'no model'"), making `route.route()` refuse `data_level == "phi"` with a named no-model stop breaks six companion test files outside `Allowed files` that directly call `route.route()` with `data_level="phi"`:

1. `tests/test_route_scenarios.py`
   - `test_writers_prefer_cloud_then_remote_but_restricted_work_stays_local` (lines 222-224): asserts `route(_make_node(stage="build", data_level="phi"), config, snapshot, NOW)["lane_id"] == "agy-local"`.
   - `test_non_normal_data_level_routes_to_available_local_lane` (lines 505-508): loops `for level in ("phi", "restricted"):` and asserts `route(_make_node(data_level=level), ...)` returns `("local", "lane-local")`.
2. `tests/test_route_lanes_invalid.py`
   - `test_valid_lanes_with_local_only_repo_and_phi_still_behave_normally` (lines 338-339): asserts `route(_make_node(data_level="phi"), config, snapshot, NOW)` returns `("lane-local", "local")`; (lines 344-347): asserts malformed remote lane with `data_level="phi"` returns `reason == "invalid_lanes_config"`.
   - `test_duplicate_lane_ids_fail_closed_in_preflight_and_route` (lines 404-408): asserts duplicate lane ID with `data_level="phi"` returns `reason == "invalid_lanes_config"`.
3. `tests/test_route_dims.py`
   - `test_preferred_work_kinds_rating_with_non_normal_data_level_stays_local_or_blocked` (lines 569-586): loops `for data_level in ("phi", "local_only"):` and asserts `route(node, ...)` returns `placement == "local"`, `lane_id == "codex-local"`.
4. `tests/test_remote_review.py`
   - `test_routing_prefers_only_configured_cross_family_remote_reviews` (lines 39-44): case `(True, ["grok"], "phi", "local", "xai")` asserts `route.route(dict(node, data_level="phi"), ...)` returns `("local", "xai")`.
5. `tests/test_m2_routing_fixtures.py`
   - `test_restricted_repo_route_api_blocks_cloud_and_vm_for_implement_and_vm_accept` (lines 309-316, 323-329): passes `data_level="phi"` for `implement` and `vm_accept` and asserts `reason in ("no_legal_candidate", "data_level_local_only")` / `reason == "data_level_local_only"`.
   - `test_restricted_repo_with_vm_free_lane_yields_zero_starts` (lines 568-573, 580-585): same assertions expecting `data_level_local_only` for `data_level="phi"`.
6. `tests/test_m2_route_vm_free_accept.py`
   - `test_vm_accept_routes_to_vm_free_without_ratings_and_blocks_restricted_repos` (lines 84-90): passes `data_level="phi"` on `vm_accept` and asserts `res["reason"] == "data_level_local_only"`.

## 2. Companion test files broken by Goal 2 (`bin/workro-run` stops when repo has no policy entry)

Under Goal 2 ("`workro-run` and `workro split` decide the level before any route, dispatch, Orca worker start or decompose call. When no model may start, or the repo has no policy entry, or the policy digest is invalid, they stop with a named reason and zero route and dispatch calls"), `bin/workro-run` must fail closed when `WORKRO_CONFIG_DIR` has no `repo-policy.json` (no policy entry for `--repo`).

The following companion test files outside `Allowed files` invoke real `bin/workro-run` subprocesses with a `WORKRO_CONFIG_DIR` that contains no `repo-policy.json` (no `legacy-policy.json`, no `config.json`) and expect `bin/workro-run` to succeed or proceed to dispatch/scope-check:

7. `tests/test_s9_batch_task_risk.py`
   - `BatchTaskRiskTests.setUp` (lines 225-235): writes only `local-exec.json` and `accept-policy.json` to `self.cfg_dir`, then runs real `bin/workro-run` subprocesses in `test_case1_mixed_small_and_high_tasks_use_own_risk_and_review_tier` and `test_case2_task_without_risk_uses_global_risk_value` asserting `proc.returncode == 0`.
8. `tests/test_workro_run_intake.py`
   - `WorkroRunIntakeScopeAndFallbackStubTests._write_configs` (lines 381-390): writes only `local-exec.json` to `self.cfg_dir`, then runs real `bin/workro-run` subprocesses asserting `proc.returncode == 0` and `"dispatch"` in `workro` calls (and `scopecheck.EXIT_OUTSIDE` on scope-refusal tests).
9. `tests/test_s9_slot_hold.py` (via `tests/cli_harness.py`)
   - `SlotHoldTests.setUp` (lines 215-225) calls `self.fixture.write_operator_configs()` in `tests/cli_harness.py` (lines 87-170), which writes `routing.json`, `lanes.json`, `limits.json`, `readings-map.json`, `local-exec.json`, and `accept-policy.json` — no `repo-policy.json` — and then launches real `bin/workro-run` subprocesses expecting them to reach dispatch/collection (`test_h1_driver_holds_one_slot_before_dispatch_through_collection`, etc.).
10. Note on in-process driver tests: `tests/test_lane_caps.py` (`_run_cap_wave`, lines 456-565, patches `preflight` and `sh`, config dir has only `limits.json`) and `tests/test_workro_run_guardrails.py` (`BatchGuardrailTests`, lines 108-150, patches `run_task`, config dir has only `limits.json`) also omit `repo-policy.json`. If batch-level data-level derivation runs before `preflight`/`run_task`, those two files would also need `repo-policy.json` in their fixtures.

(No production files outside `Allowed files` are needed — only the companion test files above.)

## Questions for operator

1. Please add the needed companion test files above to `Allowed files` so we can:
   - move the `phi`-as-local-only assertions in items 1-6 per A2 (to `local_only` or the new no-model stop as appropriate), and
   - add synthetic normal `repo-policy.json` + `legacy-policy.json` + `config.json` entries to the stub `bin/workro-run` fixtures in items 7-9 (and item 10 if batch preflight runs policy derivation before `run_task`/`preflight`).
2. Please confirm if you want `tests/cli_harness.py::write_operator_configs` to remain unchanged and add the policy files only in `tests/test_s9_slot_hold.py` (narrower blast radius), or add them in `tests/cli_harness.py` directly.
