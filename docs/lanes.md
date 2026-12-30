# 示例通道

`config/lanes.json` 只提供配置样例。使用前在仓外 `WORKRO_CONFIG_DIR` 配置实际入口，按 `probe` 验证连通性与身份，确认限额、策略和账户映射后再将可用项标为 `live`。

工作可落在本机（`local`）、远端（`remote-a`）、云端（`agy_cloud`、`agy_native_cloud`、`claude_cloud`、`codex_cloud`、`cursor_cloud`）或虚拟机（`vm_free`、`vm_pro`），由 `lanes.json` 中的 `placement` 与路由决定。纯厂商云端落点（`agy_native_cloud`、`claude_cloud`、`codex_cloud`、`cursor_cloud`）默认不占用宿主机并发上限，仅受显式分通道或云平面上限约束。

在 `repo-policy.json` 与所指 legacy 策略合并后未双侧放行（`local_only: false`）的仓库，其工作**不得离开本机**，路由会拒绝非本机落点（见 [运维指南](operator-guide.md) 第 2 节）。

| 位置（`placement`） | `config/lanes.json` 样例通道 | 初始状态 |
| --- | --- | --- |
| 本机（`local`） | `grok-local`、`cursor-local`、`agy-local`、`deepseek-local` | `entry_present_unprobed` |
| 远端（`remote-a`） | `codex-remote`、`codex-remote-oauth`（`key: "oauth"`）、`agy-remote`、`grok-remote` | `entry_present_unprobed` |
| 云端（`agy_cloud`） | `agy-cloud` | `entry_present_unprobed` |
| 虚拟机（`vm_pro` / `vm_free`） | `instabox-vm`、`grok-vm`、`deepseek-vm` | `entry_present_unprobed` |
| 云端（`claude_cloud`） | `claude-cloud` | `stopped` |
| 本机（`local`） | `gemini-app` | `forbidden` |

> 上表为仓内保守样例，不含 `codex_cloud`、`agy_native_cloud` 与 `cursor_cloud` 条目；启用这些纯云端落点时，在 `WORKRO_CONFIG_DIR/lanes.json` 与 `local-exec.json` 按需添加（见下方说明与 [运维指南](operator-guide.md)）。

构建和审阅允许策略选择位置，验证阶段限本机。部署统一使用 [主干门禁](deploy.md)，无需配置部署通道。

`vm_accept` 是独立的免密钥验证节点，在 `instabox-vm`（`vm_pro`）上匿名检出公开 GitHub 仓库的指定提交并写入账本，详见 [免密钥 VM 入口说明](specs/keyless-vm-entry.md)；`grok-vm` 接入见 [grok-vm 操作者接入](grok-vm.md)。

## 纯厂商云端与远端 OAuth 通道

- **`codex_cloud`（GPT 云端）**：在 `WORKRO_CONFIG_DIR/lanes.json` 添加 `placement: "codex_cloud"`、`agent: "codex"`、`key: "oauth"` 通道，并在 `local-exec.json` 的 `remote_dispatch_by_lane["codex-cloud"]` 配置隔离 `CODEX_HOME`（`codex_homes` / `account_homes` / `accounts_root`+`account_ids`）与中性 `worker_identity`。引擎在派发中强制中性提交身份，并在推送后拉取临时仓逐提交验签身份（`codex_cloud_non_neutral_commit_identity` / `codex_cloud_identity_check_failed`），详见 [运维指南](operator-guide.md) 第 8 节。
- **`agy_native_cloud`（AGY 原生云端）**：仅接收 `agent: "agy"`，作为纯厂商云端独立于 `agy_cloud`（不计入 `remote-a` 宿主机负载上限），并在 live-board 中单独显示为 `AGY 原生云端`，配置方式见 [运维指南](operator-guide.md) 第 6 节。
- **`remote-a` Codex OAuth**：使用 `placement: "remote-a"`、`agent: "codex"`、`key: "oauth"`（如样例中的 `codex-remote-oauth`），配合 `local-exec.json` 的 `orca.oauth_remote_accounts` 与可选 `orca.oauth_select_ssh_host` 在远端串行切换账号并落盘待确认绑定守卫，详见 [运维指南](operator-guide.md) 第 6.5 节。
- **`cursor_cloud`（Cursor 云端）**：在 `WORKRO_CONFIG_DIR/lanes.json` 添加 `placement: "cursor_cloud"` 通道并配置 `local-exec.json` 的 `cursor_cloud` 块，详见 [运维指南](operator-guide.md) 第 7 节。

## Claude 云端派发

在 `WORKRO_CONFIG_DIR/local-exec.json` 中，将 `claude_cloud.dispatch_script` 设为 `scripts/cloud/claude-cloud-dispatch.sh` 的绝对路径，将 `repos["<owner>/<repo>"]` 设为对应本地检出的绝对路径，并在 `repo_push_urls["<owner>/<repo>"]` 配置收集端使用的远端地址。适配器会将当前使用的 `WORKRO_CONFIG_DIR` 传给派发脚本；缺少对应本地检出时，脚本会以提交前退出码失败且不输出回执。

派发进程需能通过 `PATH` 找到 `python3`（3.9 或更新版本）和已登录的 `claude`。脚本只取得会话 ID；分支推送由适配器在收集阶段验证。直接运行脚本时可设置 `DISPATCH_CLAUDE_PAUSED` 暂停；创建 `~/.claude/state/claude-cloud-paused` 也会暂停通过适配器的派发。
