---
name: workro-decompose
description: Split an engineering goal into a single plan JSON and emit validated task specs with disjoint unordered ownership, graphlib dependency scheduling, and explicit risk tiers.
---

# Decompose a task

Cut the goal into the smallest tasks that can each be reviewed and merged alone.
Use depends_on only where the evidence is a real producer and consumer, never for convenience or reading order.
Keep one task when a cut would make two tasks edit the same file.
Each verify command is one plain command: no shell syntax, no pipe, no redirect, no command chain.
Name the test runner the repository already uses, scoped to files or packages this task touches.
Examples (pick the runner that matches the repo): Python
`PYTHONPATH=src python3 -B -m unittest tests.test_module`; vitest
`npx vitest run src/pkg/widget.test.ts`; Go `go test ./internal/pkg/...`; Rust
`cargo test -p crate_name`; Swift `swift test --filter PackageTests`.

Give each task one reviewable deliverable. Write its scope, acceptance criteria,
and exclusions in `task_prompt`. In `task_prompt`, a name wrapped in backticks
means a symbol that the task changes in every file that uses it, and the scope
check refuses the task when any such file is outside `allowed_files`. Write
every other name and every ordinary word without backticks.
Use exact repository-relative paths for
`allowed_files`, including companion tests when a task will edit them. Use
narrow subtree globs only when needed. Compare ownership case-insensitively by
whole path segments up to the first glob segment. `src/a` conflicts with
`src/a/test.py`, and `src/*.py` conflicts with `src/a.py`. An empty literal
prefix conflicts with every path.

Unlisted companion tests emit a non-blocking advisory warning on stderr during plan and scope checks.
Only the files a task lists in allowed_files, and its generated artifacts, count for the overlap of two tasks.
A test that a task merely reaches through an import never counts, also when another task lists that test.
Two unordered tasks that list the same file are refused as file_overlap.

## Graphlib dependency scheduling

Give every task a unique `id` and declare acyclic prerequisites with
`depends_on`. Each `depends_on` entry carries typed evidence
`{"id": "<producer>", "evidence": {"kind": "file"|"interface"|"resource", "ref": "<ref>"}}`:

- `file`: `ref` is a literal repo-relative path covered by the producer's
  `allowed_files` and listed in the consumer's `reads` or `imports`.
- `interface`: `ref` is listed in the producer's `owned_interfaces` and in the
  consumer's `reads` or `imports`.
- `resource`: `ref` uses `shared_resources` (`kind:name`) declared on both tasks.

Unordered (incomparable) tasks must have pairwise disjoint `allowed_files` and
`shared_resources`; only tasks ordered by a transitive `depends_on` path may
share files or resources.
Under workro go, a task without prerequisites starts at once from main, without the changes of the other tasks.
A task with prerequisites starts only after each of them is written, reviewed, merged and, where Workro deploys, deployed.

## Direct plan-to-task-spec workflow

Author one plan JSON with a `tasks` list. Each task declares `id`, `title`,
`task_prompt`, `allowed_files`, `verify`, `risk`, `depends_on`, `est_lines`,
optional `data_level`, and any needed evidence/routing fields (`reads`,
`imports`, `owned_interfaces`, `shared_resources`, `placement_constraint`).
`est_lines` is a non-negative integer: expected changed lines including tests.
Write it on every task. A plan without the field still passes `emit_task_specs`,
but routing puts the task in the largest complexity class, so small tasks miss
fast lanes.
Each title is one short Chinese line that says what changes, with identifiers in their original form.

```json
{
  "tasks": [
    {
      "id": "config-lint",
      "title": "新增独立的 config_lint 检查",
      "task_prompt": "Implement src/config_lint.py and unit tests in tests/test_config_lint.py.",
      "allowed_files": ["src/config_lint.py", "tests/test_config_lint.py"],
      "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_config_lint"],
      "risk": "small",
      "depends_on": [],
      "est_lines": 120,
      "data_level": "local_only",
      "owned_interfaces": ["config_lint.check"]
    },
    {
      "id": "config-lint-doc",
      "title": "说明 config_lint.check 的用法",
      "task_prompt": "Document config_lint.check usage in docs/config_lint.md.",
      "allowed_files": ["docs/config_lint.md"],
      "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_config_lint"],
      "risk": "small",
      "depends_on": [
        {"id": "config-lint", "evidence": {"kind": "interface", "ref": "config_lint.check"}}
      ],
      "est_lines": 40,
      "imports": ["config_lint.check"]
    }
  ]
}
```

Convert the plan JSON directly into runnable task specs with
`workro.plan_check.emit_task_specs(plan_doc, out_dir)`:

```sh
PYTHONPATH=src python3 -I -B -c '
import json, sys
from pathlib import Path
from workro.plan_check import emit_task_specs
plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for spec_path in emit_task_specs(plan, sys.argv[2]):
    print(spec_path)
' plan.json out_specs/
```

`emit_task_specs` validates required fields, rejects unordered `allowed_files`
or `shared_resources` overlaps and `graphlib` dependency cycles before writing
anything, writes one `<id>.json` task spec plus one `<id>.md` prompt file per
task with no hand-written per-task glue, and returns the spec paths in
topological order.

### Observation-only task metadata

Tasks may optionally include two observation-only metadata fields in the plan
JSON (which `emit_task_specs` preserves on emitted task specs when present and
omits when absent):

- `observed_work_kinds`: optional non-empty list of unique strings drawn from
  the closed allowlist: `frontend`, `plugin`, `multi_file`, `host_verify`,
  `backend`, `docs_config`, `tests`, `infra_ops`.
- `observed_est_lines`: optional non-negative integer (`>= 0`).

Both `observed_work_kinds` and `observed_est_lines` are strictly
observation-only metadata and NEVER change live routing. Live routing fields
(`work_kinds`, `est_lines`, `size`, `risk`, `min_tier`) remain completely
untouched and independent of these fields.

## Task-spec JSON

Each emitted `<id>.json` matches the format accepted by
`bin/workro-run --task-spec`:

```json
{
  "id": "config-lint",
  "title": "新增独立的 config_lint 检查",
  "task_file": "config-lint.md",
  "allowed_files": ["src/config_lint.py", "tests/test_config_lint.py"],
  "verify": ["PYTHONPATH=src python3 -B -m unittest tests.test_config_lint"],
  "risk": "small",
  "depends_on": [],
  "data_level": "local_only",
  "placement_constraint": "host:local"
}
```

Resolve `task_file` relative to the JSON file. Supply a nonempty title, file
list, and deterministic `verify` commands that fail on regressions. Set
`data_level` to `normal`, `local_only`, or `phi`, or omit it to inherit the
required CLI `--data-level`. The `local_only` and `phi` levels keep both
implementation and review local. Optional `placement_constraint` overrides
`--implement-placement` for this task using a compatible placement,
`host:<alias>`, `lane:<id>`, bare ID, or `<agent>@<placement>`. Optional
`observed_work_kinds` and `observed_est_lines` may also appear on emitted task
specs as observation-only metadata without affecting live routing.

## Risk and dispatch

Use `--risk small` (the default) for narrow, low-impact changes, `--risk normal`
for ordinary implementation changes, and `--risk high` for sensitive changes
such as access policy, credentials handling, or permission gates. Elevate
uncertain changes to `high`. High-risk runs require two passing reviews from
distinct reviewer families, both independent of the writer's family. `--risk`
applies to the whole invocation. Run tasks that need different tiers in
separate invocations.

You can re-check emitted specs at any time with
`PYTHONPATH=src python3 -B -m workro.plan_check --plan <out_dir>/*.json`. Pass
each emitted spec as a separate `--task-spec` argument to `bin/workro-run` and
dispatch only after validation succeeds.
