# Wave 4 Preregistration Manifest Schema (`w4-manifest-v1`)

This document defines the preregistration manifest format and the offline verification evidence contract for the Wave 4 live acceptance run (`src/workro/w4_verify.py`).

## 1. Top-Level Manifest Object

A Wave 4 manifest is a JSON object with no duplicate keys.

| Field | Type | Required | Description |
|---|---|---|---|
| `schema_version` | string | Yes | Must be `"w4-manifest-v1"`. |
| `manifest_id` | string | Yes | Non-empty identifier for the preregistered batch (e.g. `"w4-synthetic-demo"`). |
| `description` | string | No | Optional human-readable summary of the batch. |
| `caps` | object | Yes | Declared worker concurrency caps used by invariant I4. |
| `tasks` | array[Task] | Yes | Exactly **10** task objects forming a valid acyclic DAG. |

### `caps` Object

| Field | Type | Required | Description |
|---|---|---|---|
| `per_plane` | object | Yes | Non-empty mapping from canonical plane name (`remote_a`, `vm`, `claude_cloud`, `agy_cloud`, `local`) to a positive integer cap (`>= 1`). |
| `max_inflight` | integer | No | Optional global in-flight cap (`>= 1`). Effective total cap is `min(max_inflight, sum(per_plane.values()))` when provided, or `sum(per_plane.values())` otherwise. |

## 2. Task Object (`tasks[]`)

| Field | Type | Required | Description |
|---|---|---|---|
| `id` | string | Yes | Unique non-empty identifier with no whitespace (e.g. `"w4-t01"`). |
| `title` | string | Yes | Non-empty task title. |
| `allowed_files` | array[string] | Yes | Non-empty list of repo-relative POSIX paths (validated via `workro.plan_check` and `workro.scopecheck`). Every touched module must include its companion tests. |
| `verify` | array[string] | Yes | Non-empty list of verification commands for the task. |
| `est_lines` | integer | Yes | Strict positive integer (`>= 1`) estimating changed line count. |
| `depends_on` | array[DepEdge] | Yes | Dependency edges (empty array `[]` for ready root tasks). Must form an acyclic DAG. |
| `owned_interfaces` | array[string] | No | Interface references this task produces. |
| `reads` | array[string] | No | File or interface references this task consumes. |
| `imports` | array[string] | No | File or interface references this task imports. |
| `shared_resources` | array[string] | No | Shared resources in the planner's `kind:name` format, e.g. `generated_artifact:build/output.json`. |
| `expected_plane` | string | Yes | Expected execution plane hint: one of `"remote_a"`, `"vm"`, `"claude_cloud"`, `"agy_cloud"`, `"local"`. |
| `fallback_planes` | array[string] | No | Optional ordered list of canonical fallback plane hints. |
| `pitfall_check` | boolean | No | Marks a task dedicated to checking a known acceptance pitfall (default `false`). |
| `pitfall_note` | string | No | Optional description of the pitfall exercised when `pitfall_check` is `true`. |

### `depends_on` Edge Object (`DepEdge`)

Each dependency edge declares an upstream task and typed evidence justifying the ordering edge:

| Field | Type | Required | Description |
|---|---|---|---|
| `id` | string | Yes | ID of an upstream task present in `tasks` (no self-dependency or duplicate dependency ID within a task). |
| `evidence` | object | Yes | Typed dependency justification `{ "kind": ..., "ref": ... }`. |

#### `evidence` Object

| Field | Type | Required | Description |
|---|---|---|---|
| `kind` | string | Yes | Enum: `"interface"`, `"file"`, or `"resource"`. |
| `ref` | string | Yes | Non-empty reference string without leading or trailing whitespace. |

`workro.plan_check` validates that the declarations support each edge:

- `interface`: The producer lists `ref` in `owned_interfaces`, and the consumer lists it in `reads` or `imports`.
- `file`: The producer's `allowed_files` covers the literal repo-relative `ref`, and the consumer lists it in `reads` or `imports`.
- `resource`: Both tasks declare the shared resource in `shared_resources`, using planner-supported types such as `lockfile`, `migration_seq`, `generated_artifact`, or `deploy_target`.

## 3. Canonical Planes

Ledger `placement` values normalize to canonical planes as follows:

| Canonical Plane | Accepted `placement` Values | Counts toward I3? |
|---|---|---|
| `remote_a` | `remote-a`, `remote_a`, `remote`, `remote-*`, `remote_*` | No |
| `vm` | `vm`, `vm_pro`, `vm_*`, `vm-*` | Yes |
| `claude_cloud` | `claude_cloud`, `claude-cloud` | Yes |
| `agy_cloud` | `agy_cloud`, `agy-cloud` | Yes |
| `local` | `local`, `local_orca_worker`, `local_*`, `local-*` | Yes |

## 4. Offline Verification Invariants (I1–I6)

`workro.w4_verify.verify(manifest, ledger_path, ci_records, deploy_records)` evaluates six invariants. Missing or unreadable evidence always fails with a typed `reason` string and never passes.

- **I1 (Parallel safety & companion tests):**
  - Reuses `workro.plan_check` (`dependency_graph`, `find_cycles`, `group_waves`, `paths_conflict`, `_reject_unordered_overlaps`, `_allowed_batch_paths`, `_checkout_test_imports`) to guarantee an acyclic DAG and zero `allowed_files` overlap between any incomparable pair of tasks (ordered ancestor/descendant pairs may overlap).
  - Reuses `workro.scopecheck` (`check_scope`, `_allowed_set`, `_allowed_workro_modules`, `_extract_workro_imports`) so every touched module includes all tracked companion tests and at least one declared companion test in `allowed_files`.
- **I2 (First-pass review approval):**
  - Every task must have review evidence in the ledger, and at least **7 of 10** tasks must be approved on their first review pass (no prior review rejection/rework, first review outcome is approval on attempt 1).
- **I3 (Implementations outside `remote_a`):**
  - Measured from each task's accepted implementation `receipt` event in the ledger (`placement` field required).
  - At least **5 of 10** accepted implementations must come from at least **2** distinct planes other than `remote_a` (`vm`, `claude_cloud`, `agy_cloud`, `local`).
- **I4 (Peak in-flight workers & idle eligible slot-seconds):**
  - Pairs every worker `submit` with its terminal `receipt` (`t_receipt > t_submit`) to form verified in-flight intervals `[t_submit, t_receipt)`. Non-terminal receipts (e.g. `before_submit_point`, `backpressure`, `retryable_failed`, `writer_unconfirmed`, or unconfirmed remote failures) do not close an in-flight interval; unclosed or invalid worker intervals fail.
  - Peak simultaneous verified in-flight workers must be in **[4, 6]** across at least 2 distinct planes.
  - Using manifest `depends_on` and declared `caps`, computes continuous sweep-line `idle_eligible_slot_seconds / eligible_slot_seconds` while runnable demand exists (`idle_eligible = min(waiting, max(0, total_cap - active))`, `eligible = min(total_cap, active + waiting)`). Ratio must be strictly under **10%** (`< 0.10`).
- **I5 (Zero-quota fallback & PR CI duration):**
  - At least one observed zero-quota fallback event in the ledger: either a `route` event excluding a candidate due to quota exhaustion followed immediately by a same-node/same-role fallback `submit` off the excluded candidate/plane, or a pre-submit quota failure (`dispatch_failed` with `status == "pre_submit_failure"` or pre-submit `receipt` with quota/exhausted reason or `readings_state == "exhausted"`) followed immediately by a same-node/same-role fallback `submit` on a different lane/placement (a same-lane retry or a later review submit does not qualify).
  - If an excluded route candidate resolves to a canonical plane, the fallback submit must identify a different canonical plane. A lane change or a placement alias change alone (e.g. `vm_pro` to `vm`) does not qualify.
  - `ci_records` must cover all 10 tasks with passing PR CI runs, and **every** PR CI run must complete in `<= 300` seconds.
- **I6 (Unified `deploy-main` & independent lifecycle timestamps):**
  - All 10 tasks must be merged in the ledger and deployed via `deploy-main` through **one** reviewed `main_sha` (40/64-char hex) with `drift == 0`.
  - Offline replay verifies 7 independent, strictly increasing lifecycle timestamps for every task: `intake < write < review < pr < ci < merge < deployed`.

## 5. Companion Input Formats

### CI Records (`--ci C`)

JSON array (or `{"runs": [...]}` / JSONL) of PR CI run objects:

```json
[
  {
    "task_id": "w4-t01",
    "pr_number": 101,
    "run_id": "ci-101",
    "status": "passed",
    "started_at": "2026-12-13T10:05:00Z",
    "completed_at": "2026-12-13T10:07:30Z",
    "duration_s": 150
  }
]
```

### Deploy Records (`--deploy D`)

JSON object, array, or `{"deployments": [...]}` / JSONL of `deploy-main` records:

```json
[
  {
    "command": "deploy-main",
    "main_sha": "1111111111111111111111111111111111111111",
    "reviewed": true,
    "drift": 0,
    "deployed_at": "2026-12-13T10:30:00Z",
    "included_tasks": ["w4-t01", "w4-t02", "w4-t03", "w4-t04", "w4-t05", "w4-t06", "w4-t07", "w4-t08", "w4-t09", "w4-t10"]
  }
]
```

## 6. CLI Usage

```sh
PYTHONPATH=src python3 -m workro.w4_verify \
  --manifest examples/w4/manifest.example.json \
  --ledger /path/to/ledger.jsonl \
  --ci /path/to/ci_records.json \
  --deploy /path/to/deploy_records.json
```

Exits `0` when all invariants `I1`–`I6` pass, `1` when any invariant fails or evidence is missing, and `2` on invalid CLI arguments.
