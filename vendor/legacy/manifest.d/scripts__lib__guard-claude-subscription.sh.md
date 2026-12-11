# `vendor/legacy/scripts/lib/guard-claude-subscription.sh`
- 来源路径：`scripts/lib/guard-claude-subscription.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：被 source 的订阅路径守卫；`ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN` 非空则拒绝，标准错误只写变量名
- 脱敏改动（共 1 处）：
  - `xtrace`: 相对 workflow 来源，非空判断由 `"${ANTHROPIC_API_KEY:-}"` / `"${ANTHROPIC_AUTH_TOKEN:-}"` 改为 `"${ANTHROPIC_API_KEY:+x}"` / `"${ANTHROPIC_AUTH_TOKEN:+x}"`。`set -x` 跟踪不再展开这两个变量的值；未设置或空串仍放行，非空仍拒绝，标准错误只写固定标记和变量名
