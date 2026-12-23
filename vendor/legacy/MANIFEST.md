# Legacy 脚本收录清单（vendor/legacy）

原始收录从旧工作流仓库只读基线提取三个入口脚本及其可达依赖闭包，仅做公开化脱敏与失败关闭（fail-closed）环境变量替换。

- **来源基线提交**：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`（`origin/main`）
- **入口一**：`vendor/legacy/scripts/cloud/agy-dispatch.sh`（`dispatch` / `wait` / `quota`）
- **入口二**：`vendor/legacy/scripts/vm/lease.sh`（VM 租约分配与释放）
- **入口三**：`vendor/legacy/scripts/cloud/cursor-dispatch.sh`（向 Cursor 云端代理派发有界任务，成功末行输出 `agent=<id> branch=workro/<task> url=<...>`）
- Workro uses `workro/<task>` for both dispatch scripts. Their launch commands derive the branch from `--task`. Only agy `wait` accepts `--branch`.
- collection of a Cursor cloud result is done by the caller polling the task branch head, no vendored collect tool.

## 已收录文件

各已收录文件的来源与脱敏改动记录按文件分片存放于 `manifest.d/`（文件名将相对于 `vendor/legacy/` 的路径中的 `/` 替换为 `__` 并加 `.md` 后缀，例如 `manifest.d/scripts__cloud__agy-dispatch.sh.md`）。

The CI scope script and high-risk path list have their own source commit recorded in their manifest shards.

部署门禁来自只读基线 `3e4fe0b1cb58a6d442e97342179974238cdd1738`。四个文件直接放入仓库根下的 `scripts/`，不保留第二份部署入口。分片文件名沿用来源路径，Python 模块在本仓改用下划线。

- [主入口](manifest.d/scripts__deploy-main.sh.md)
- [漂移检查](manifest.d/scripts__drift-check.sh.md)
- [门禁壳库](manifest.d/scripts__lib__deploy-gate.sh.md)
- [审阅与游标](manifest.d/scripts__lib__deploy-gate.py.md)

---

## 未收录文件（not vendored）

以下路径在静态追踪中被引用或提及，但不属于核心派发/回收/租约能力、属于控制台/机队余量/会话唤醒/私有配置，故标注 `not vendored`，原调用点保持不动（缺失时告警跳过或由环境变量接管并失败关闭）：

- `scripts/console/cloud-task-register.sh` — `not vendored`：控制台任务登记工具（`agy-dispatch.sh` 与 `cursor-dispatch.sh` 仅尽力调用，缺失时告警不影响主退出码）。
- `scripts/fleet/capacity.sh`（及 `scripts/fleet/capacity.py`） — `not vendored`：依赖私有主机与私有网关容器的机队余量预检工具（`cursor-dispatch.sh` 检查文件存在后才调用，缺失时告警并照常派发）。
- `scripts/cloud/dispatch-watch.sh` — `not vendored`：Orca 会话唤醒哨兵（强依赖 `orca` 定时自动化与会话编排，不负责直接向调用方返回指定 Cursor agent 的完成状态与分支提交；Cursor 云端结果由调用方轮询任务分支头，仓库不收录回收工具）。
- `scripts/console/mainline_board.py` — `not vendored`：控制台看板状态回写工具（`agy-dispatch.sh` 检查文件存在后才调用，缺失时告警跳过）。
- `scripts/console/repo-policy.json` — `not vendored`：旧控制台私有仓库策略清单（仅含真实私有仓库名与本机绝对路径）；改为由运维通过 `WORKRO_REPO_POLICY` 指定，未设则失败关闭。

---

## 运维必须配置的环境变量

| 变量名 | 使用位置 | 必填条件与未设行为 | 说明 |
| --- | --- | --- | --- |
| `WORKRO_REMOTE_HOST` | `agy-dispatch.sh`（`--host` 远端转发） | 远端转发未传 `--host <host>` 或传空时失败关闭（非零退出） | 远端 SSH 主机别名（如 `host-x`），无内置默认值 |
| `WORKRO_VENDOR_ROOT` | `agy-dispatch.sh`（`host_forward`） | 使用 `--host` 远端转发且未设 `WORKRO_REMOTE_VENDOR_ROOT` 时失败关闭 | 远端机器上 `vendor/legacy` 根目录路径 |
| `WORKRO_REMOTE_VENDOR_ROOT` | `agy-dispatch.sh`（`host_forward`） | 可选；优先于 `WORKRO_VENDOR_ROOT` | 远端与本机目录布局不同时覆盖远端 `vendor/legacy` 根目录 |
| `WORKRO_REMOTE_REPO_POLICY` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发，远端未配时失败关闭 | `--host` 转发时映射为远端 `WORKRO_REPO_POLICY`（如 `/opt/workro/repo-policy.json`） |
| `WORKRO_REMOTE_CLOUD_LANE_FILE` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发，远端未配时失败关闭 | `--host` 转发时映射为远端 `WORKRO_CLOUD_LANE_FILE`（如 `/opt/workro/cloud-lane.txt`） |
| `WORKRO_REMOTE_POLICY_REQUIRED` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发 | `--host` 转发时映射为远端 `WORKRO_POLICY_REQUIRED`（如 `org-a/repo-1 org-a/repo-2`） |
| `WORKRO_REMOTE_ATTACHED_REPOS` | `agy-dispatch.sh`（`host_forward`） | 可选（可设为空串 `""`）；未设时不转发 | `--host` 转发时映射为远端 `WORKRO_ATTACHED_REPOS`（如 `org-a/repo-a org-a/repo-b`） |
| `WORKRO_REMOTE_SSH_REMOTE_PREFIX` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发 | `--host` 转发时映射为远端 `WORKRO_SSH_REMOTE_PREFIX`（如 `ssh://git-host.example/`） |
| `WORKRO_REPO_POLICY` | `agy-dispatch.sh`、`cursor-dispatch.sh`、`policy.sh` | 派发出机门 / 仓守卫校验时必填；未设时按 `policy_unavailable` / `local_only=true` 失败关闭 | 运维侧仓库策略 JSON 文件路径 |
| `WORKRO_CLOUD_LANE_FILE` | `agy-dispatch.sh`、`cursor-dispatch.sh`、`policy.sh` | 派发出机门 / 仓守卫校验时必填；未设时按 `lane_unavailable` / `not_listed` 失败关闭 | 运维侧允许上云仓库清单文件路径 |
| `WORKRO_POLICY_REQUIRED` | `agy-dispatch.sh`、`cursor-dispatch.sh` | 可选（空串表示不额外要求必含键） | 空格分隔的策略文件必含条目键（如 `owner/name`） |
| `WORKRO_CURSOR_API_KEY_FILE` | `cursor-dispatch.sh`、`cloud_return.py` | 派发校验（含 `--dry-run`）与 Cursor API 鉴权请求必填；`cursor-dispatch.sh` 须为当前用户拥有的 `0600` 普通文件，未设或不合规时失败关闭（`cursor-dispatch.sh` 退出 `2`，`cloud_return.py` 退出 `21`） | Cursor API 密钥文件路径（如 `/opt/workro/cursor-api-key`），脚本绝不打印密钥或其路径 |
| `WORKRO_ATTACHED_REPOS` | `agy-dispatch.sh`（`--where cloud`） | 云端模式派发时必须显式设置（无附加仓时可设为空串 `""`）；未设则失败关闭 | 空格分隔的已挂载仓库列表（如 `owner/repo-a owner/repo-b`） |
| `WORKRO_SSH_REMOTE_PREFIX` | `agy-dispatch.sh` | 可选（默认构造 GitHub SSH 远端前缀） | 本机模式使用 `--key-file` 时的 Git SSH 远端前缀 |
| `WORKRO_AGY_SETTINGS_FILE` | `agy-dispatch.sh` | 派发校验 `trustedWorkspaces` 时必填；未设则以退出码 `10` 失败关闭 | Agy 信任配置文件路径，无内置默认值 |
| `WORKRO_CLOUD_STATE_DIR` | `agy-dispatch.sh` | 非远端转发模式（含显式 `--cwd`、`--where local`、`--dry-run` 及无 `--task-dir` 的 `wait`）必填（非根目录的绝对路径且不含 `..`）；未设或非法则以退出码 `2` 失败关闭 | 云端派发运行态目录（承载启动目录、任务索引与本机克隆），无内置默认值 |
| `WORKRO_CLOUD_PAUSE_FILE` | `agy-dispatch.sh` | 非本机模式或 `--host` 转发派发前必填；未设则以退出码 `66` 失败关闭 | 云端派发暂停开关文件路径，无内置默认值 |
| `WORKRO_CONSOLE_STATE_DIR` | `agy-dispatch.sh`、`cursor-dispatch.sh` | 可选（用于可选控制台登记簿；未设时告警跳过登记，不回退默认路径） | 控制台登记状态目录，无内置默认值 |
| `WORKRO_DEPLOY_KEY_FILE` | `agy-dispatch.sh` | 可选（无默认值；本机模式由 `--key-file` 显式传入） | 历史常量占位环境变量 |
| `AGY_ORCA_WORKTREE` | `agy-dispatch.sh` | 无界面多工作区环境可选（亦可用 `--worktree` 传入） | Orca 工作区选择器 |
| `AGY_QUOTA_MIN_PCT` | `agy-dispatch.sh` | 可选（默认 10） | 派发前额度预检下限百分比 |
| `WORKRO_VM_STATE_BASE` | `lease.sh`、`instabox-api.sh`、`suite-entry.sh` | 非测试模式必填（非根目录的绝对路径且不含 `..`）；未设或非法则失败关闭 | VM 状态根目录（`VM_STATE` / `VM_SHARED` / `CONSOLE_STATE` 覆盖均受其约束），无内置默认值 |
| `WORKRO_INSTABOX_KEY_DIR` | `instabox-api.sh` | 非测试模式且账户 `key_source=file` 时必填（绝对路径且不含 `..`）；未设则失败关闭 | Instabox 文件密钥目录（`<dir>/<id>`），无内置默认值 |
| `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX` | `instabox-api.sh` | 账户 `key_source=keychain` 时必填（仅 `[A-Za-z0-9._-]`）；未设则失败关闭 | Instabox Keychain 服务名前缀（`<prefix>.<id>`），无内置默认值 |
| `VM_STATE` / `VM_SHARED` / `VM_TIERS` / `CONSOLE_STATE` | `lease.sh`、`instabox-api.sh`、`suite-entry.sh` | 可选（非测试模式按 `WORKRO_VM_STATE_BASE` 约束生效；测试模式照单全收） | VM 租约状态目录、账户表、档次表与控制台状态目录 |
| `WORKRO_VM_PROVIDERS_DIR` | `provider.sh` | 可选（非根目录绝对路径、无 `..`、非符号链接目录；未设默认同目录 `providers/`） | 服务商注册表目录覆盖 |
| `WORKRO_INSTABOX_BIN` | `providers/instabox.sh` | 可选（缺省 `instabox`） | Instabox CLI 可执行路径覆盖（测试或隔离环境用） |
| `WORKRO_PI_BIN` / `WORKRO_NPM_BIN` | `writer-setup.sh` | 可选（缺省 `pi` / `npm`） | 写者镜像脚本本机探测桩路径 |
| `GROK_AUTH_SOURCE` | `grok-cli/grok-home.sh` | 构造私有 `GROK_HOME` 时必填（绝对路径、无 `..`）；未设失败关闭 | Grok 源凭据文件路径（不默认回退 `$HOME/.grok/auth.json`） |
| `WORKRO_GROK_SANDBOX_DEST` / `WORKRO_GROK_SANDBOX_TMP` / `WORKRO_GROK_BACKUP_DIR` | `grok-cli/install-sandbox.sh` | 必填（非根目录绝对路径、无 `..`）；未设以 `22` 失败关闭 | `sandbox.toml` 写入目标、临时目录及覆盖前备份目录 |
| `GROK_AUDIT_MODEL` / `WORKRO_GROK_AUDIT_BASE` / `WORKRO_GROK_AUDIT_VERSIONS_FILE` | `grok-cli/audit.sh` | 模型与运行根目录必填（运行根目录须非根目录绝对路径、无 `..`）；未设以 `22` 失败关闭 | Grok 审计门模型、运行隔离目录与可选认证版本清单 |
| `WORKRO_GROK_RUNNER_CACHE` | `grok-cli/runner.sh` | 必填（非根目录绝对路径、无 `..`）；未设以 `22` 失败关闭 | Grok runner 锁与控制面缓存目录 |
| `STATE_DIR` | `cloud_return.py` | 必填；未设或为空时以退出码 `64` 失败关闭 | 云端回收中继状态与锁文件目录，无内置默认值 |

## 行为变更（相对来源基线）

相对来源提交的原样逻辑，下列九处是行为修正：

1. `cursor-dispatch.sh`：HTTP 200 的任一成功字段（含 `id`、`target.url`）若含本机密钥原文或其 Basic 编码，在写入结果文件、进入 shell 变量、打到标准输出或交给登记器之前，按畸形响应退出 `7`。比对只在已经读到密钥的 Python 步骤内完成，密钥不进 argv、不进 shell 变量。
2. `cursor-dispatch.sh`：先按 HTTP 状态决定退出码（`401`/`403` 为 `4`，`429` 为 `8`），额度关键字只用于其余状态。因此 `429` 且正文为 `rate_limit_exceeded` 退出 `8`，`401` 且正文含 `usage` 退出 `4`；其余状态上的额度拒绝仍退出 `3`。
3. `cursor-dispatch.sh`：HTTP 非 2xx 失败只输出 HTTP 状态码与去首尾空白后的服务端错误码（仅当其完全匹配 `[A-Za-z0-9_.-]{1,64}` 且不含本机密钥时原样输出，否则固定输出 `unknown`），不再输出任何 `message`/`detail`/`details`/`error_description` 正文；额度/计费分类只依据 HTTP 状态码与去首尾空白后的错误码（不扫描消息正文，消息含 `usage` 的 400 仍退出 `5`）；收到 HTTP 状态前的网络/套接字异常（退出 `9`）只输出固定诊断文本，不输出异常正文。
4. `agy-dispatch.sh`：`--where local` 克隆建分支路径当 `--base` 为完整 40 位十六进制提交 SHA 时，不再按 `origin/<base>` 检出，改为确认提交存在（缺失时经 `dgit fetch --no-tags --depth=1 origin <sha>` 拉取并核验提交对象）后分离头指针检出并核对 `HEAD` 一致，再创建任务分支 `workro/<task>`；固定前言在 `--base` 为 40 位十六进制提交 SHA 时同样改用基线提交 `<sha>`（`--where cloud` 明确指示拉取并从 `<sha>` 建分支且严禁从 `origin/main` 开工，不再拼出无效的 `origin/<sha>`）；分支名基线保持 `origin/<base>` 行为不变。
5. `providers/instabox.sh`：`caps` 遇共享账户表 `instabox.quota_route` 显式为 `null` 时与缺键同样处理（`route_rank` 为 `null`、`route_order_ok` 为 `true`），不再把免费档健康账户报成路由顺序配置错误；非数组、含非法条目或 `instabox` 非对象等其余畸形形状仍报 `route_order_ok=false`。
6. `agy-dispatch.sh`：`--where local` 不再以 `agy -i` 加 expect 按键驱动交互界面（权限提示会挂住会话），改走 Agy 官方无头模式 `agy -p … --mode auto --settings <会话级 JSON> --output-format json --print-timeout <有界秒数>`，会话级放行清单去掉 `tool:manage_task`；包装器把结果 JSON 的 `status` 与退出码写入任务目录 `headless-status.json` 并把 SIGTERM 转发到 agy 自己的进程组（先 TERM、宽限后 KILL；经 setpgrp / setsid 离组的进程归 OS cgroup 或终端拆除，不在范围内）；`wait` 只认该摘要（先读摘要再取分支尖），`SUCCESS` 才按既有允许写入清单核对后只推送那一个已核对提交，`--out` 取结果 JSON 的 `result` 字段，`WAITING`（20）与 `ERROR` 等（22）立即失败且不推送。`--where cloud` 不变。
7. `agy-dispatch.sh`：`--where local` 无头模式下 agy 1.5.31 会自动拒绝需要自定义权限的内置工具调用（如 `update_steps`）并以 `status=SUCCESS`、退出 0、空回复、非空 `denied_actions` 结束本轮。包装器与 `wait` 现把非空 `denied_actions` 列表（即使 `SUCCESS` 且退出 0）判为 `DENIED`：`headless-status.json` 记 `status=DENIED` 与 `denied_actions` 名称，`wait` 以 22 立即失败、标准输出 `status=DENIED`、标准错误列出被拒动作，不推送、不转人工；本机固定前言新增一条：无头模式禁止调用 `update_steps`、`manage_task`、`ask_question`、`schedule`、`invoke_subagent`，长命令直接等它跑完。会话级 `permissions.allow` 不变。
8. `agy-dispatch.sh`：`wait` 增加有界看门狗（`python3 -I -B` 按子进程树限时，`SIGTERM` 宽限后 `SIGKILL`，子进程保持与 `wait` 同进程组以便外层整组 `SIGKILL` 一并回收，且子进程自身非零/被信号结束归为 `1` 不与 `124`/`129`/`130`/`143` 混淆），覆盖 `orca agent list`/`agent read`/`terminal read`、轮询休眠与超时后的 `orca terminal close`，避免读终端卡死越过截止时间；经 `--host` 远端转发时在 `--timeout` 前预留短余量以在调用方本机截止前完成清理退出，保持 `ssh -n` 非 PTY 流、绝不用 `ssh -tt`；看门狗到期返回 `124` 前若任务目录已有本机 `headless-status.json`，非 `SUCCESS` 状态（如 `ERROR`、`WAITING`、`DENIED`）按既有立即失败口径退出并报告真实状态，`SUCCESS` 且退出 `0` 仍按既有完成与推送路径收尾，均不以 `124` 掩盖。不新增文本/正则扫描，`agy -p`、推送规则、提问文件处理与 `--where cloud` 均不变。
9. `cursor-dispatch.sh`：创建调用收到 HTTP 400–499（不含 `408`/`409`/`425`/`429`）且正文为完整 JSON 对象、任意深度不含非空 `id`/`agentId` 键值且不含 `bc-` 代理 id 文本时（含 `401`/`402`/`403` 及带额度错误码的 `400`），以新退出码 `10` 结束（主壳透传 `10`），同时在 stderr 保留原有单行分类（额度/认证/其他、HTTP 状态码与错误码），供调用方判定未启动并切换下一条车道；形如 `[invalid_argument] Error` 的 `error` 字符串按既有错误码正则、长度上限与本机密钥比对规则提取括号内错误码，其余服务端正文仍不输出；`408`/`409`/`425`/`5xx`/重定向/超时/截断或不可读正文/非 JSON 对象/含代理 id 保持原退出码，`429` 仍退出 `8`，发请求前余量预检仍退出 `3`。
