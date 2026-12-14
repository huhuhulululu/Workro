# Wave 4 live2 Plan Report (`8d6b30f674f05e9f83c9da7f99dc6a7f555754ce`)

## Summary of Changes

1. **Replaced `w4-t02` and `w4-t08` (keeping the `02 -> 08` `interface` edge):**
   - **Why `w4-t02` was replaced:** PR #188 (`8d6b30f674f05e9f83c9da7f99dc6a7f555754ce`, `fix(claude_cloud): carry handover acceptance commands into writer spec (#132 item 3)`) merged into `main`. It added `_claude_acceptance_commands` and updated `_claude_spec_document` in `src/workro/cursor_cloud.py` to include both a structured `"acceptance"` array and an inline `"Acceptance commands ..."` block in `spec["goal"]`, plus regression tests in `tests/test_claude_cloud.py` and `tests/test_claude_cloud_dispatch_script.py`.
   - **Why `w4-t08` was also replaced:** Old `w4-t08` ("Complete issue #132 item 3 by rendering the adapter's `verify_commands` array in the Claude writer prompt") was superseded by PR #188, which emitted `"acceptance"` (not `"verify_commands"`), already rendered the commands into `spec["goal"]` forwarded by `scripts/cloud/claude-cloud-dispatch.sh`, and verified prompt delivery in `tests/test_claude_cloud_dispatch_script.py::test_spec_acceptance_commands_reach_cloud_prompt`.
   - **Replacement producer `w4-t02` (`src/workro/remote_adapter.py`, `est_lines=50`):**
     - Verified open on `8d6b30f`: `remote_adapter._check_call` (line 135, used by `submit()` and `watch()`) leaks `OverflowError: int too large to convert to float` on `timeout=10**400` and accepts unbounded finite floats like `1e300` before spawning the external entry (causing `selectors.DefaultSelector.select()` / `proc.wait()` to fail with `OverflowError`).
     - Defines `MAX_TIMEOUT_S = 86400.0` and public interface `workro.remote_adapter.validate_timeout(value, *, max_timeout_s=MAX_TIMEOUT_S) -> float`, wired into `_check_call`, `submit`, and `watch`.
     - `allowed_files`: `src/workro/remote_adapter.py`, `tests/test_remote_adapter.py`, `tests/test_remote_scenarios.py` (disjoint from all other tasks; passes `scopecheck` and runs in ~1.1s).
   - **Replacement consumer `w4-t08` (`src/workro/remote_suite.py`, `est_lines=45`):**
     - Verified open on `8d6b30f`: `remote_suite._valid_timeout` (line 14, used in `_load_suite_config:47` and `run_remote_suite:93`) calls `math.isfinite(v)` directly and leaks `OverflowError: int too large to convert to float` on `10**400` instead of returning `("refused", None, "", "suite_entry_invalid")`.
     - Consumes `workro.remote_adapter.validate_timeout` (`remote_suite.py` already imports `remote_adapter` at line 8 and uses `remote_adapter.validate_entry_path`).
     - `allowed_files`: `src/workro/remote_suite.py`, `tests/test_remote_suite.py` (disjoint from all other tasks, including `w4-t02`; passes `scopecheck` and runs in ~1.2s).
     - Also keeps PR CI fast (avoids macOS `test_remote_dispatch.py` / `test_cursor_cloud.py` suites that pushed PR #188 to 7m08s vs the 300s I5 cap).

2. **Verified all 8 other tasks remain open on `8d6b30f` (no file renames needed):**
   - `w4-t01` (`src/workro/bench_report.py:204-216`): `_snapshot_covers` still raises `OverflowError` on `"99999999d"` (`read_at - span` outside `try`) and `ValueError` on 5000-digit windows (`int()` string-digit limit).
   - `w4-t03` (`scripts/ci/select_pr_tests.py:148-172`): still direct-only matching; `module_dependents` does not exist.
   - `w4-t04` (`src/workro/w4_verify.py:1065-1091`): `seen_dispatches` is still reset per task inside `for tid in task_ids:` at line 1073.
   - `w4-t05` (`src/workro/plane_status.py:18-24`): `_activation_times` still calls `_parse_timestamp(value)` which leaks `OverflowError` on `10**400`.
   - `w4-t06` (`src/workro/vm_adapter.py:911-932`): `build_vm_task_id` still formats `f"-a{attempt}-f{fence}"` at line 919 before bounding magnitude.
   - `w4-t07` (`src/workro/bench_report.py:121-136`): `_configured_usage_snapshot` still returns `None` on config/fetch errors, causing `_paid_spend` to silently fall back to `_spend(events)`.
   - `w4-t09` (`.github/workflows/ci.yml:74`): still uses `git diff --name-only -z --no-renames --diff-filter=d`; `scripts/ci/changed_paths.py` does not exist.
   - `w4-t10` (`src/workro/w4_verify.py:1405-1415`): I5 Mechanism 2 still accepts same-plane lane retries when `not same_lane and diff_lane`.

3. **Updated caps, plane assignments, and per-task spec artifacts:**
   - `caps`: `{"max_inflight": 6, "per_plane": {"claude_cloud": 4, "agy_cloud": 2}}`.
   - `claude_cloud` (`placement_constraint: "lane:claude-cloud"`, `fallback_planes: ["agy_cloud"]`): `w4-t02`, `w4-t04`, `w4-t05`, `w4-t06`, `w4-t08`, `w4-t10`.
   - `agy_cloud` (`placement_constraint: "lane:agy-cloud"`, `fallback_planes: ["claude_cloud"]`): `w4-t01`, `w4-t03`, `w4-t07`, `w4-t09`.
   - DAG shape preserved: 6 roots (`w4-t01`..`w4-t06`) + 4 children (`w4-t07`..`w4-t10`) with the exact four edges: `01->07` (`file`), `02->08` (`interface`), `03->09` (`interface`), `04->10` (`file`).
   - Added `w4live2/manifest.json`, `w4live2/w4-t01.json`..`w4-t10.json`, and `w4live2/w4-t01.md`..`w4-t10.md`.
