---
name: workro-decompose
description: Split an engineering goal into independently verifiable task specs with disjoint file ownership, dependency waves, and explicit risk tiers.
---

# Decompose a task

Give each task one reviewable deliverable. Write its scope, acceptance criteria,
and exclusions in the task prompt. Use exact repository-relative paths for
`allowed_files`, including companion tests. Use narrow subtree globs only when
needed. Compare ownership case-insensitively by whole path segments up to the
first glob segment. `src/a` conflicts with `src/a/test.py`, and `src/*.py`
conflicts with `src/a.py`. An empty literal prefix conflicts with every path.

Group tasks with pairwise disjoint `allowed_files` into a wave. Give planning
specs unique `id` values and express acyclic prerequisites with `depends_on`.
Use later waves for shared files, shared generated artifacts, and consumers of
new interfaces or fixtures. Wait for prerequisites to merge before launching a
later wave. One `bin/workro-run` invocation runs one wave, subject to its worker
limit. It treats dependencies as planning metadata and launches the batch
without dependency ordering.

## Task-spec JSON

```json
{
  "task_file": "lint.md",
  "allowed_files": ["src/config_lint.py", "tests/test_config_lint.py"],
  "verify": ["PYTHONPATH=src python3 -m unittest tests.test_config_lint"],
  "title": "Add a standalone config linter",
  "data_level": "local_only",
  "placement_constraint": "host:local"
}
```

Resolve `task_file` relative to the JSON file. Supply a nonempty title and file
list. Use deterministic `verify` commands that fail on regressions. An omitted
`verify` uses the repository's acceptance policy. Set `data_level` to `normal`,
`local_only`, or `phi`, or inherit the required CLI `--data-level`. The
`local_only` and `phi` levels keep both implementation and review local.
Optional `placement_constraint` overrides `--implement-placement` for this task.
Use a compatible placement, `host:<alias>`, `lane:<id>`, bare ID, or
`<agent>@<placement>`.

## Risk and dispatch

Use `--risk small` (the default) for narrow, low-impact changes, `--risk normal`
for ordinary implementation changes, and `--risk high` for sensitive changes
such as access policy, credentials handling, or permission gates. Elevate
uncertain changes to `high`. High-risk runs require two passing reviews from
distinct reviewer families, both independent of the writer's family. `--risk`
applies to the whole invocation. Run tasks that need different tiers in
separate invocations.

Validate dependencies with `PYTHONPATH=src python3 -m workro.plan_check --plan`
followed by all spec paths. Before dispatch, run the same check without `--plan`
on each wave's spec paths to enforce zero overlap for the entire wave. Pass each
spec in that wave as a separate `--task-spec` argument and dispatch only after
validation succeeds.
