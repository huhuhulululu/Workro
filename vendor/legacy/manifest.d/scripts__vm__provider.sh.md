# `vendor/legacy/scripts/vm/provider.sh`
- 来源路径：`scripts/vm/provider.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：VM 服务商统一接口分发器（`--list` 与 `<provider> <action>` 分发、注册表目录防符号链接校验、改动/使用机器前经同仓 `../legion/policy.sh` 做 `PROVIDER_REPO` 出机门硬拦截，失败即关闭）
- 脱敏改动（共 2 处）：
  - `env-name`: 覆盖注册表目录的环境变量改名为 `WORKRO_VM_PROVIDERS_DIR`，并强制拒绝非绝对路径、`..` 与符号链接目录
  - `symlink-guard`: 枚举与分发服务商脚本及加载 `policy.sh` 时拒绝符号链接
