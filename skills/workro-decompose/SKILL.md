---
name: workro-decompose
description: Split one engineering goal into disjoint, auto-verifiable Workro task specs with explicit allowed_files, data_level, dependency edges, and parallel-safety validation.
---

# Workro Task Decomposition

Use this workflow when splitting a single engineering goal into one or more Workro task specs for `bin/workro-run --task-spec <spec.json>`.

## Decomposition Rules

1. **One deliverable per task**: Each spec must produce one cohesive, reviewable PR with a clear scope and explicit non-goals in its `task_file`. Keep tasks small enough to review in one pass.
2. **Explicit `allowed_files`**: List exact repo-relative files (or tightly scoped subtrees) the worker may modify, including companion test files (`workro.scopecheck` flags referenced identifiers and companion tests outside `allowed_files`). Never use repo-wide patterns (`*`, `**`, `*.py`, `.`)—an empty literal prefix conflicts with every other task.
3. **Auto-checkable `verify` command**: Provide non-empty, deterministic commands that exit `0` on pass and non-zero on failure so Workro can re-run them in a clean checkout during `accept` (e.g., `python3 -m unittest ...` and `python3 scripts/leak_scan.py`). Avoid manual-only checks.
4. **`data_level`**: Set `"normal"`, `"local_only"`, or `"phi"` per spec when tasks in a batch differ (or omit to inherit `--data-level` from `bin/workro-run`). Any non-`"normal"` value locks both implement and review execution to local lanes.
5. **Dependency edges & batch boundaries**: Declare ordering with `depends_on` (or `hard_deps` in graph splits) referencing unique upstream task `id` values whenever a task depends on another task's API, schema, or files. Dependencies must form an acyclic DAG. **One `bin/workro-run` batch is one wave**: `bin/workro-run --task-spec ...` launches every given spec concurrently and does not order by `depends_on`, so dependent tasks must go in later `bin/workro-run` batches after upstream tasks merge.
6. **Zero owned-file overlap within one wave**: Tasks running in the same parallel wave (no dependency edge between them) must have pairwise disjoint `allowed_files`. Overlap is checked case-insensitively on the segment-wise literal prefix before the first glob metacharacter (`*`, `?`, `[`): `src/a` and `src/ab` are disjoint, while `src/a` and `src/a/x.py` or `src/*.py` and `src/x.py` conflict.
7. **When to serialize instead**: Put tasks in sequential waves (connected by `depends_on`) rather than running them in parallel when:
   - Two tasks must edit the same file (shared CLI entrypoint, router, schema, lockfile, or migration sequence).
   - Task B builds on interfaces, types, or test fixtures created by Task A.
   - Both tasks regenerate the same derived artifact.
   Prefer creating new logic in disjoint modules in Wave 1 and wiring shared entrypoints in Wave 2.

## Task-Spec JSON Shape (`bin/workro-run --task-spec`)

| Field | Required | Notes |
|---|---|---|
| `task_file` | Yes | Prompt file path relative to the spec JSON directory |
| `allowed_files` | Yes | Non-empty list of repo-relative paths/patterns the worker may edit |
| `title` | Yes | Non-empty PR title |
| `verify` | No | Non-empty list of shell commands (falls back to `accept-policy.json`) |
| `data_level` | No | `"normal"`, `"local_only"`, or `"phi"` (falls back to `--data-level`) |
| `id`, `depends_on` | Plan | Optional planning fields checked by `workro.plan_check` (ignored by `bin/workro-run`) |

## Worked Example

Goal: add a standalone config linter module, an offline audit note that stays local, and then wire the linter into the shared CLI entrypoint.

**Wave 1 — parallel (disjoint `allowed_files`):**

`specs/wave1-linter.json`:
```json
{
  "id": "w1-linter",
  "task_file": "w1-linter.md",
  "allowed_files": ["src/workro/config_lint.py", "tests/test_config_lint.py"],
  "verify": [
    "PYTHONPATH=src python3 -m unittest tests/test_config_lint.py",
    "python3 scripts/leak_scan.py"
  ],
  "title": "feat: add standalone config linter",
  "data_level": "normal"
}
```

`specs/wave1-audit-note.json`:
```json
{
  "id": "w1-audit-note",
  "task_file": "w1-audit-note.md",
  "allowed_files": ["docs/config-lint-checklist.md"],
  "verify": ["python3 scripts/leak_scan.py"],
  "title": "docs: add config lint checklist",
  "data_level": "local_only"
}
```

**Wave 2 — serialized (touches shared CLI entrypoint after Wave 1 merges):**

`specs/wave2-cli.json`:
```json
{
  "id": "w2-cli",
  "depends_on": ["w1-linter"],
  "task_file": "w2-cli.md",
  "allowed_files": ["src/workro/cli.py", "tests/test_cli.py"],
  "verify": [
    "PYTHONPATH=src python3 -m unittest tests/test_cli.py",
    "python3 scripts/leak_scan.py"
  ],
  "title": "feat: wire config linter into workro CLI",
  "data_level": "normal"
}
```

## Pre-Dispatch Parallel-Safety Check

One `bin/workro-run` invocation runs all passed `--task-spec` files concurrently in a single wave. Always run the default single-wave check on each batch before launching it—any `allowed_files` overlap inside that batch fails with exit `1`, even if `depends_on` is set:

```sh
# 1. Whole-plan check: groups specs into dependency waves and checks overlap inside each wave
PYTHONPATH=src python3 -m workro.plan_check --plan specs/wave1-linter.json specs/wave1-audit-note.json specs/wave2-cli.json

# 2. Single-wave batch check (default): unconditional overlap check for one workro-run batch
PYTHONPATH=src python3 -m workro.plan_check specs/wave1-linter.json specs/wave1-audit-note.json
```

Exit codes: `0` = safe (`{"conflicts": [], "cycles": [], "ok": true}` plus `"waves"` in `--plan` mode); `1` = file overlap or dependency cycle; `2` = malformed spec or duplicate task ID (JSON diagnostic with `"error"`).

> Note: CLI wiring into `workro plan --check-parallel` is a later task. Until that lands, invoke `python3 -m workro.plan_check` directly before running `bin/workro-run`.

Dispatch Wave 1 in one `bin/workro-run` batch; only after `w1-linter` merges, dispatch Wave 2 in a separate batch:

```sh
WORKRO_CONFIG_DIR=/path/to/workro-config \
  bin/workro-run --repo owner/name --data-level normal \
    --task-spec specs/wave1-linter.json \
    --task-spec specs/wave1-audit-note.json
```
