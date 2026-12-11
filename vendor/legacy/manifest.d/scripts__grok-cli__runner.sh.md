# `vendor/legacy/scripts/grok-cli/runner.sh`
- 来源路径：`scripts/grok-cli/runner.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：Grok CLI 无头两阶段驱动与三层 cross-check（保持对 `../codex-utils.sh`、`../codex-cli/stall-watch.sh`、`../codex-cli/schema-strict-check.sh`、`./grok-home.sh`、`./sandbox.toml.template` 的相对路径解析）
- 脱敏改动（共 1 处）：
  - `cache-root`: 锁与控制面缓存根目录改为必填 `WORKRO_GROK_RUNNER_CACHE`（非根目录绝对路径且不含 `..`，未设以 `22` 失败关闭）
