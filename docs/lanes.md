# 示例通道

`config/lanes.json` 只提供配置样例。使用前在仓外 `WORKRO_CONFIG_DIR` 配置实际入口，按 `probe` 验证连通性与身份，确认限额、策略和账户映射后再将可用项标为 `live`。

| 位置 | 通道 | 初始状态 |
| --- | --- | --- |
| 本机 | `grok-local`、`cursor-local`、`agy-local` | `entry_present_unprobed` |
| 远端 | `codex-remote`、`agy-remote`、`grok-remote` | `entry_present_unprobed` |
| 云端 | `agy-cloud` | `entry_present_unprobed` |
| 虚拟机 | `instabox-vm`、`grok-vm` | `entry_present_unprobed` |
| 云端 | `claude-cloud` | `stopped` |
| 本机 | `gemini-app` | `forbidden` |

构建和审阅允许策略选择位置，验证阶段限本机。部署统一使用[主干门禁](deploy.md)，无需配置部署通道。
