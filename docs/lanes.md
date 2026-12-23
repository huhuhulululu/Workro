# 示例通道

`config/lanes.json` 只提供配置样例。使用前在仓外 `WORKRO_CONFIG_DIR` 配置实际入口，按 `probe` 验证连通性与身份，确认限额、策略和账户映射后再将可用项标为 `live`。

工作可落在本机、远端、云端（含 Agy 原生云端、Claude 云端与 **Cursor 云端**，落点 `cursor_cloud`）或虚拟机等位置，由 `lanes.json` 中的 `placement` 与路由决定。下表仅摘录该样例，**没有** Cursor 云端通道（仅有本机 `cursor-local`）；要在 Cursor 云端执行，须在 `WORKRO_CONFIG_DIR/lanes.json` 另行添加 `placement: "cursor_cloud"` 的通道，详见 [运维指南](operator-guide.md) 第 9 节。

在 `repo-policy.json` 与所指 legacy 策略合并后对该仓标记 `local_only: true` 的仓库，其工作**不得离开本机**，路由会拒绝非本机落点（见 [运维指南](operator-guide.md) 第 2 节）。

| 位置 | 通道 | 初始状态 |
| --- | --- | --- |
| 本机 | `grok-local`、`cursor-local`、`agy-local` | `entry_present_unprobed` |
| 远端 | `codex-remote`、`agy-remote`、`grok-remote` | `entry_present_unprobed` |
| 云端 | `agy-cloud` | `entry_present_unprobed` |
| 虚拟机 | `instabox-vm`、`grok-vm` | `entry_present_unprobed` |
| 云端 | `claude-cloud` | `stopped` |
| 本机 | `gemini-app` | `forbidden` |

构建和审阅允许策略选择位置，验证阶段限本机。部署统一使用[主干门禁](deploy.md)，无需配置部署通道。

`vm_accept` 是独立的免密钥验证节点。它在 `instabox-vm` 上匿名检出公开 GitHub 仓库的指定提交，并把验证结果写入账本。`vm_pro` 仅接收该节点。配置和批次依赖用法见[免密钥 VM 入口说明](specs/keyless-vm-entry.md)。

## Claude 云端派发

在 `WORKRO_CONFIG_DIR/local-exec.json` 中，将 `claude_cloud.dispatch_script` 设为 `scripts/cloud/claude-cloud-dispatch.sh` 的绝对路径，将 `repos["<owner>/<repo>"]` 设为对应本地检出的绝对路径，并在 `repo_push_urls["<owner>/<repo>"]` 配置收集端使用的远端地址。适配器会将当前使用的 `WORKRO_CONFIG_DIR` 传给派发脚本；缺少对应本地检出时，脚本会以提交前退出码失败且不输出回执。

派发进程需能通过 `PATH` 找到 `python3`（3.9 或更新版本）和已登录的 `claude`。脚本只取得会话 ID；分支推送由适配器在收集阶段验证。直接运行脚本时可设置 `DISPATCH_CLAUDE_PAUSED` 暂停；创建 `~/.claude/state/claude-cloud-paused` 也会暂停通过适配器的派发。
