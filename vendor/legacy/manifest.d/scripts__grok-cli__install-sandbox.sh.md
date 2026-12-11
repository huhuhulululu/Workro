# `vendor/legacy/scripts/grok-cli/install-sandbox.sh`
- 来源路径：`scripts/grok-cli/install-sandbox.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：渲染并校验/安装 `sandbox.toml` 模板
- 脱敏改动（共 1 处）：
  - `paths`: 目标、临时目录与备份目录改为显式环境变量 `WORKRO_GROK_SANDBOX_DEST`、`WORKRO_GROK_SANDBOX_TMP`、`WORKRO_GROK_BACKUP_DIR`（非根目录绝对路径且不含 `..`，未设以 `22` 失败关闭）
