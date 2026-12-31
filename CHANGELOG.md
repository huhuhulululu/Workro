# Changelog

All notable changes to Workro are documented in this file.

The format follows Keep a Changelog and this project adheres to Semantic Versioning.

## [1.0.0]

### Added

- Pure Python 3.9+ standard-library orchestration engine with PEP 517 `setuptools` packaging (`pyproject.toml`), `workro` and `aro` console entrypoints, `--version`, and ASCII English `--help`.
- End-to-end `workro go` workflow and `bin/workro-run` runner (single task and `--task-spec` batch execution) backed by an append-only tamper-checked ledger, fail-closed `repo-policy.json` (with legacy union merge and `phi` no-model enforcement), cross-family review binding, and isolated clean-checkout verification (`verify_commands` and `verify_groups`).
- Resource-aware multi-plane routing and dispatch across local, remote, cloud, and VM placements (`local`, `remote-a` with Codex OAuth account selection, `agy_cloud`, `agy_native_cloud`, `codex_cloud`, `claude_cloud`, `cursor_cloud`, `vm_free`, `vm_pro`), in-flight dispatch caps, and gateway quota snapshot fallback when no capacity script is configured.
- Operational diagnostics and lifecycle commands: `workro init`, `workro doctor` (including `--start-check`, `--role secondary`, and `--no-gateway-exec`), `workro probe`, `workro occupancy`, `workro stop`, `workro release`, and `workro reconcile`.
- Zero-dependency OS I/O and validation helper module (`workro.sys_io`) providing symlink-safe atomic writes (`O_NOFOLLOW`, `fsync`, optional `dir_fsync`), regular-file reads, POSIX process-group reaping, and shared strict-int and ASCII control-character helpers.
- Signed-merge and deployment verification tooling (`scripts/deploy-main.sh`, `scripts/drift-check.sh`), detached checkout loader (`workro.engine_checkout`), tracked-file leak scanner (`scripts/leak_scan.py`), and CI 8-brick `merge-gate` sharding with a symlinked-`TMPDIR` compatibility guard (`tests/test_i593_w8_ci_symlink_guard.py`).

### Changed

- Modularized core orchestration subsystems with full facade and monkeypatch compatibility: `cli_go`, `codex_cloud`, `cursor_cloud_review`, `orca_remote_exec`, `vm_remote_exec`, `vm_breaker`, `vm_git`, `route_complexity`, `route_paid`, `readings_proc`, `readings_parse`, `review_leg`, `verify_swift`, and `verify_suggest`, while pruning dead legacy routing and vendor hooks.
- Unified secret pattern detection and redaction (`workro.secret_patterns`, `workro.redact`) across ledger, preflight, acceptance, readings, probe, notification, and subprocess error paths (including `API_KEY` and `ACCESS_TOKEN` redaction), and standardized atomic file writes across fleet, probe, notification, VM breaker, CLI, and slot state writers through `workro.sys_io`.

### Fixed

- Non-editable wheel installations now bundle `catalog/model-info.json` and `skills/workro-decompose/SKILL.md` alongside `config/*.json`; `workro.policy.default_catalog_path()` and `workro.intake_split.default_skill_path()` prefer the source checkout first and fall back to installed wheel `share/workro` data files while preserving regular-file and no-symlink checks.
- Hardened deployment, merge, and process-reaping reliability: retry transient `git fetch` lag and recover stale deploy locks in `scripts/deploy-main.sh` and merge workflows, retry `main_moved` with single-branch clones, and harden `SIGTERM`/`SIGKILL` process-group reaping across Linux and macOS.
