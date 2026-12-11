# `vendor/legacy/scripts/grok-cli/audit.sh`
- 来源路径：`scripts/grok-cli/audit.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：Grok 只读审计门（`review` / `challenge`；隔离副本、私有 `GROK_HOME`、`review-schema.jq` 复核）
- 脱敏改动（共 4 处）：
  - `comment`: 移除私有网关专有名称
  - `model-and-versions`: 移除 `../models.conf` 与本地版本文件隐式回退，改为显式环境变量 `GROK_AUDIT_MODEL` 及 `GROK_AUDIT_VERSIONS` / `WORKRO_GROK_AUDIT_VERSIONS_FILE`（未设失败关闭）
  - `sandbox-check`: 移除对 `$HOME/.grok/sandbox.toml` 的直接读取，改为校验同目录模板 `sandbox.toml.template`
  - `run-base`: 运行根目录改为必填 `WORKRO_GROK_AUDIT_BASE`（非根目录绝对路径且不含 `..`，未设以 `22` 失败关闭）
