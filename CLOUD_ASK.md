# Blocked: Goal 1, Goal 2, and Goal 4 require edits outside `Allowed files` (companion tests and `src/workro/remote_dispatch.py`)

Base commit `5a85ea2613493ffa000007e4e0b46e2ce041a7cf` was verified first: all 5 statements under **Facts at the base** are accurate at the base.

Implementing Goals 1, 2, and 4 as specified cannot pass the required acceptance commands and the unchanged companion test suite without modifying files outside `Allowed files`. Per the task rule (*"If a result needs a file outside the allowed list, or a fact above is wrong at the base, stop and report which and why"*), I am stopping here and reporting every required out-of-scope file and exact conflict.

---

## 1. Goal 4 (`check_vm_suitability` refusing missing `data_level`) requires `src/workro/remote_dispatch.py` and 2 companion test files

Goal 4 states:
> `check_vm_suitability` and the `route.py` `None` leniency accept only `"normal"`; an explicit `None` or a missing level is refused with a named reason.

Out-of-scope files affected:
1. **`src/workro/remote_dispatch.py` (L2351-2352)** — outside `Allowed files`:
   - `_execute_vm_free_writer` constructs `writer_task = {"type": "implement", "verify_commands": list(verify)}` **without `"data_level"`** and calls `vm_adapter.check_vm_suitability(writer_task)`.
   - If `check_vm_suitability` refuses a missing `"data_level"`, every `vm_free` writer dispatch is rejected with `vm_unsuitable_data_level`.
   - This breaks **`tests.test_s9_vm_suitability_runner`** (which is one of the required verify commands: `UnpinnedVmFreeDispatchTests.test_unpinned_vm_free_dispatch_allows_single_unittest_plus_leak_scan`) as well as companion tests **`tests/test_s9_vm_writer_e2e.py`**, **`tests/test_s9_vm_writer_fail_detail.py`**, and **`tests/test_s9_vm_writer_shared.py`**.
2. **`tests/test_vm_lease_scenarios.py` (L571-579)** — companion test, unchanged:
   - Calls `run_writer.execute(..., task={"task_text": "Edit src/app.py", "verify_commands": []}, ...)` without `"data_level"`. `VMWriterAdapter.execute` calls `check_vm_suitability(task)` (`src/workro/vm_adapter.py:2029`) before the breaker check, so `res3.status` becomes `"refused"` instead of `"breaker_tripped"`.
3. **`tests/test_s9_vm_lease_runtime.py` (L622-635)** — companion test, unchanged:
   - `run_writer()` calls `writer.execute(..., task={"task_text": "Edit greeting"}, ...)` without `"data_level"` across 7 tests asserting `result.status == "succeeded"`.

---

## 2. Goal 4 (`route.py:1672` `parse_node_egress` refusing missing `data_level`) conflicts with `tests/_helpers_route.py`, `tests/fixtures/replay/*.json`, and ~15 companion route/gate/replay tests

In `src/workro/route.py:1672`, `if node.get("data_level") not in (None, "normal"): return None` currently accepts both explicit `None` and an omitted `"data_level"` key. If omitted `"data_level"` is refused:
1. **`tests/_helpers_route.py` (L253-280)** — companion helper, unchanged: `make_node(..., data_level=None)` omits `"data_level"` whenever `data_level` is not supplied.
2. **`tests/fixtures/replay/R1.json`, `R2.json`, `S1.json`, `S2.json`** — outside `Allowed files`: all replay node fixtures omit `"data_level"`.
3. **`tests/test_gates.py` (L42-43, L132-136, L180)** — companion test, unchanged: uses `S2.json`'s `non_phi_review` (missing `"data_level"`) as its positive control asserting `may_egress(...) is True` and `local_only(...) is False`.
4. **`tests/test_route_dims.py` (L82-109, L347, L516)** and **`tests/test_route_lanes_invalid.py` (L85-94, L136, L431)** — companion tests, unchanged: directly assert `parse_node_egress(node, ...)` is not `None` and `may_egress(...)` is `True` for nodes without `"data_level"`.
5. Companion tests calling `route()` on `_make_node()` / replay fixtures and asserting remote/cloud/VM placement (which requires `parse_node_egress` to return non-`None`):
   - `tests/test_route_scenarios.py`
   - `tests/test_m2_routing_fixtures.py`
   - `tests/test_m2_route_vm_free_accept.py`
   - `tests/test_m2_vm_free_breaker.py`
   - `tests/test_m3c_small_fast_lane.py`
   - `tests/test_replay.py`
   - `tests/test_replay_scenarios.py`
   - `tests/test_route_bundle.py`
   - `tests/test_route_implement_ranking.py`
   - `tests/test_remote_review.py`
   - `tests/test_s9_last_resort_review.py`
   - `tests/test_s9_last_resort_two_seat.py`
   - `tests/test_s9_paid_unknown_fallback.py`
   - `tests/test_s9_remote_load_route.py`
   - `tests/test_s9_s_tier_fast_lane.py`

---

## 3. Goal 1 + A2 (`phi` = no-model level, no route) conflicts with 7 companion test files and 1 replay fixture

Goal 1 + A2 state that `phi` is the no-model level (no route may start) and old tests using `phi` to mean "local lanes allowed" move to `local_only` (or the new no-model stop for PHI tests). The following out-of-scope companion tests directly assert the old `phi` routing behavior on `workro.route.route()`:
1. **`tests/test_route_scenarios.py` (L222-224, L505-508)**: asserts `route(_make_node(..., data_level="phi"), ...)` returns `"agy-local"` and `("local", "lane-local")`.
2. **`tests/test_remote_review.py` (L39-43)**: asserts `route.route(dict(node, data_level="phi"), ...)` returns `("local", "xai")`.
3. **`tests/test_route_lanes_invalid.py` (L338-347, L404-407)**: asserts `route(_make_node(data_level="phi"), ...)` returns `("lane-local", "local")` on valid lanes, and `reason == "invalid_lanes_config"` on malformed/duplicate lanes.
4. **`tests/test_route_dims.py` (L569-597)**: asserts `route(node, ...)` with `data_level="phi"` returns `placement="local"`, `lane_id="codex-local"`, `agent="codex"`.
5. **`tests/test_m2_route_vm_free_accept.py` (L84-90)**: asserts `vm_accept` with `data_level="phi"` returns `reason == "data_level_local_only"`.
6. **`tests/test_m2_routing_fixtures.py` (L309-329, L568-586)**: asserts `data_level="phi"` returns `reason == "data_level_local_only"` (`vm_accept`) or `reason in ("no_legal_candidate", "data_level_local_only")` (`implement`).
7. **`tests/test_replay.py` (L50)** + **`tests/fixtures/replay/S2.json` (L3-18)**: `phi_implement` carries `data.repo_class == "phi"` and `_assert_s2` asserts `phi_result["reason"] == "no_legal_candidate"`.

---

## 4. Goal 2 (`workro-run` stops when repo has no policy entry / missing `repo-policy.json`) conflicts with 2 companion test files

Goal 2 states that `workro-run` stops with a named reason and zero route/dispatch calls when the repo has no policy entry or the policy digest is invalid. Two out-of-scope companion tests invoke `bin/workro-run` with a config directory containing only `local-exec.json` (no `repo-policy.json` or `legacy-policy.json`):
1. **`tests/test_workro_run_guardrails.py` (L482-590, L593-678)**: `test_driver_auto_reroutes_on_pre_submit_failure_without_human_message_and_handles_terminals` and `test_dead_reviewer_reroutes_to_a_second_verdict_and_other_orca_failures_stop` run `bin/workro-run` with only `cfg/local-exec.json` and assert `code == 0` with `route`/`dispatch` calls.
2. **`tests/test_workro_run_intake.py` (L380-388 `_write_configs`, L439-850 `WorkroRunIntakeScopeTests`)**: writes only `cfg/local-exec.json`, yet expects `test_intake_allows_unittest_discover_with_non_python_fixtures` to exit `0` and dispatch, and expects scope-check refusal tests to reach `scopecheck.EXIT_OUTSIDE` instead of stopping earlier on missing repo policy.

---

## Question for Operator

How would you like to proceed?
1. **Expand `Allowed files`** to include `src/workro/remote_dispatch.py` and the affected companion test/fixture files listed in sections 1-4 above, so Goals 1-4 can be enforced completely with all companion tests updated per A2.
2. Or, if the companion tests must stay frozen in this round, please specify which behavioral relaxations you want (for example: whether Goal 4 should reject only explicit `None` while keeping missing `data_level` compatible for existing callers/fixtures, and how `route.py` / `workro-run` should handle the unchanged companion suites).
