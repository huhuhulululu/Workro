# `vendor/legacy/scripts/grok-cli/grok-home.sh`
- 来源路径：`scripts/grok-cli/grok-home.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：私有 `GROK_HOME` 构造与凭据副本隔离库（去除刷新令牌、渲染 `sandbox.toml`、令牌泄漏扫描、隔离 `GH_ENV`）
- 脱敏改动（共 1 处）：
  - `auth-source`: `gh_src_auth` 移除 `$HOME/.grok/auth.json` 默认回退，改为必填 `GROK_AUTH_SOURCE`（绝对路径且不含 `..`，未设失败关闭）
