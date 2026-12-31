# Changelog

All notable changes to Workro are documented in this file.

The format follows Keep a Changelog and this project adheres to Semantic Versioning.

## [1.0.0]

### Added

- Pure Python 3.9+ standard-library orchestration engine with PEP 517 `setuptools` packaging (`pyproject.toml`), `workro` and `aro` console entrypoints, `--version`, and ASCII English `--help`.
- End-to-end `workro go` workflow and `bin/workro-run` runner (single task and `--task-spec` batch execution) backed by an append-only tamper-checked ledger, fail-closed `repo-policy.json` (with legacy union merge and `phi` no-model enforcement), cross-family review binding, and isolated clean-checkout verification (`verify_commands` and `verify_groups`).
- Resource-aware routing and dispatch across local, remote, cloud, and VM placements (`local`, `remote-a`, `agy_cloud`, `agy_native_cloud`, `codex_cloud`, `claude_cloud`, `cursor_cloud`, `vm_free`, `vm_pro`), in-flight dispatch caps, and gateway quota snapshot fallback when no capacity script is configured.
- Operational diagnostics and lifecycle commands: `workro init`, `workro doctor` (including `--start-check`, `--role secondary`, and `--no-gateway-exec`), `workro probe`, `workro occupancy`, `workro stop`, `workro release`, and `workro reconcile`.
- Signed-merge and deployment verification tooling (`scripts/deploy-main.sh`, `scripts/drift-check.sh`), detached checkout loader (`workro.engine_checkout`), and tracked-file leak scanner (`scripts/leak_scan.py`).

### Fixed

- Non-editable wheel installations now bundle `catalog/model-info.json` and `skills/workro-decompose/SKILL.md` alongside `config/*.json`; `workro.policy.default_catalog_path()` and `workro.intake_split.default_skill_path()` prefer the source checkout first and fall back to installed wheel `share/workro` data files while preserving regular-file and no-symlink checks.
