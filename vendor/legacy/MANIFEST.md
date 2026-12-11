# Legacy 脚本收录清单（vendor/legacy）

本目录从旧工作流仓库只读基线原样提取三个入口脚本及其可达依赖闭包，仅做公开化脱敏与失败关闭（fail-closed）环境变量替换，不重写逻辑。

- **来源基线提交**：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`（`origin/main`）
- **入口一**：`vendor/legacy/scripts/cloud/agy-dispatch.sh`（`dispatch` / `wait` / `quota`）
- **入口二**：`vendor/legacy/scripts/vm/lease.sh`（VM 租约分配与释放）
- **入口三**：`vendor/legacy/scripts/cloud/cursor-dispatch.sh`（向 Cursor 云端代理派发有界任务，成功末行输出 `agent=<id> branch=cursor/<task> url=<...>`）
- collection of a Cursor cloud result is done by the caller polling the task branch head, no vendored collect tool.

## 已收录文件

### 1. `vendor/legacy/scripts/cloud/agy-dispatch.sh`
- 来源路径：`scripts/cloud/agy-dispatch.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：入口一（Agy 云端/本机派发、等待回收、额度只读查询与远端转发包装）
- `wait` 在因提问文件退出 20 之前，把本轮已检查的任务分支尖上的 `CLOUD_ASK.md` 按 `ask-begin` / `ask| ` / `ask-end` 写到标准输出（先按 UTF-8 解码，非法字节换成 U+FFFD，再经既有 `scrub_cloud_secrets` 脱敏；`lines` 为 `str.splitlines()` 拆开后的行数，超过 60 行只输出前 60 行且 `truncated=1`；每行去掉除制表符外的 Cc 与全部 Cf，再按字符边界截到至多 400 字节，输出始终是合法 UTF-8；读不到则 `unreadable=1`），原有 `status=` 行与退出码不变
- 脱敏改动（共 17 处）：
  - `comment`: 文件头本机模式说明中写死的 Git SSH 远端前缀字面量替换为文字说明「GitHub SSH 地址前缀」
  - `comment`: 文件头远端转发说明中写死的宿主目录脚本路径替换为 `${WORKRO_VENDOR_ROOT}/scripts/cloud/agy-dispatch.sh`，并注明远端主机由 `--host` 或 `WORKRO_REMOTE_HOST` 提供（未设失败关闭）
  - `comment`: 退出码 10 与控制台登记注释中写死的本机工具设置与状态路径替换为 `WORKRO_AGY_SETTINGS_FILE` 与 `WORKRO_CONSOLE_STATE_DIR` 说明
  - `constant`: 硬编码的已挂载仓库列表常量改为读取 `WORKRO_ATTACHED_REPOS`（云端模式未设置时失败关闭）
  - `constant`: 写死的 Git SSH 远端前缀字面量改为由变量拼接并允许 `WORKRO_SSH_REMOTE_PREFIX` 覆盖（消除静态邮箱形态匹配）
  - `constant`: 历史部署密钥默认路径改为读取 `WORKRO_DEPLOY_KEY_FILE`（无默认值）
  - `constant`: 写死的 Agy 设置文件路径、控制台状态目录、云端任务状态目录与云端暂停开关文件路径分别替换为 `WORKRO_AGY_SETTINGS_FILE`、`WORKRO_CONSOLE_STATE_DIR`、`WORKRO_CLOUD_STATE_DIR`、`WORKRO_CLOUD_PAUSE_FILE`（均无默认值，使用时未设失败关闭或告警跳过可选登记）
  - `constant`: 写死的仓策略路径、上云清单路径及私有仓库/绝对路径必填键列表分别替换为 `WORKRO_REPO_POLICY`、`WORKRO_CLOUD_LANE_FILE`、`WORKRO_POLICY_REQUIRED`（未设时由出机门失败关闭）
  - `secret-regex`: 内置 `_C_SECRET_LB` 与 `_C_SECRET_RE` 密钥形态正则，移除对已删除 `vmrun.sh` 的静态读取依赖
  - `host-forward-arg`: `host_forward` 解析 `--host` 缺省值/空值改为读取 `WORKRO_REMOTE_HOST` 并在未设时失败关闭
  - `host-forward-path`: `host_forward` 远端执行脚本路径由硬编码宿主目录路径改为读取 `WORKRO_REMOTE_VENDOR_ROOT` / `WORKRO_VENDOR_ROOT`（未设失败关闭）
  - `quota-host`: `run_quota` 解析 `--host` 缺省值/空值改为读取 `WORKRO_REMOTE_HOST`（未设失败关闭）
  - `wait-host`: `run_wait` 解析 `--host` 缺省值/空值改为读取 `WORKRO_REMOTE_HOST`（未设失败关闭）
  - `dispatch-host`: 主派发入口解析 `--host` 缺省值/空值改为读取 `WORKRO_REMOTE_HOST`（未设失败关闭）
  - `local-git-email`: 本机克隆提交身份的固定邮箱字面量替换为 `WORKRO_LOCAL_GIT_EMAIL`（未设失败关闭）
  - `fail-closed-pause`: 云端暂停开关检查在 `WORKRO_CLOUD_PAUSE_FILE` 未设时直接以退出码 `66` 失败关闭
  - `fail-closed-state-settings`: 非远端转发模式（含显式 `--cwd`、`--where local` 与 `--dry-run`）在建临时目录、读凭据及调用任何外部命令前即校验 `WORKRO_CLOUD_STATE_DIR`（绝对路径且不含 `..`，未设/非法以退出码 `2` 失败关闭）；`check_trusted_workspace` 在 `WORKRO_AGY_SETTINGS_FILE` 未设时以退出码 `10` 失败关闭

### 2. `vendor/legacy/scripts/cloud/agy-key-driver.exp`
- 来源路径：`scripts/cloud/agy-key-driver.exp`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `agy-dispatch.sh`（`C_KEY_DRIVER`）拉起的 expect 终端驱动
- 脱敏改动（共 3 处）：
  - `state-base`: 非测试模式运行态根目录移除默认宿主布局路径，改为必填 `WORKRO_VM_STATE_BASE`（绝对路径且不含 `..`，未设失败关闭）
  - `key-dir`: `vm_key_path` 移除默认密钥目录路径，非测试模式改为读取 `WORKRO_INSTABOX_KEY_DIR`（未设失败关闭）；测试模式若同时设置了 `WORKRO_INSTABOX_KEY_DIR` 则禁止 `VM_TEST_KEY_DIR` 落于其下
  - `keychain-prefix`: `_vm_key_read_impl` 的 Keychain 服务名前缀改为读取 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`（未设或含非法字符时失败关闭，不内置服务名）

### 3. `vendor/legacy/scripts/cloud/prompt-tail.md`
- 来源路径：`scripts/cloud/prompt-tail.md`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `agy-dispatch.sh` 与 `cursor-dispatch.sh`（`TAIL_FILE`）共同读取并附加到任务书末尾的共用结尾；`agy-dispatch.sh --where local` 时跳过「通用要求：」之前的推送段，只附加其余共用段
- 脱敏改动（共 3 处）：
  - `state-base`: 非测试模式运行态根目录移除默认宿主布局路径，改为必填 `WORKRO_VM_STATE_BASE`（绝对路径且不含 `..`，未设失败关闭）
  - `key-dir`: `vm_key_path` 移除默认密钥目录路径，非测试模式改为读取 `WORKRO_INSTABOX_KEY_DIR`（未设失败关闭）；测试模式若同时设置了 `WORKRO_INSTABOX_KEY_DIR` 则禁止 `VM_TEST_KEY_DIR` 落于其下
  - `keychain-prefix`: `_vm_key_read_impl` 的 Keychain 服务名前缀改为读取 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`（未设或含非法字符时失败关闭，不内置服务名）

### 4. `vendor/legacy/scripts/lib/with-timeout.sh`
- 来源路径：`scripts/lib/with-timeout.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `agy-dispatch.sh`（`C_WITH_TIMEOUT`）调用的跨平台进程组硬超时包装
- 脱敏改动（共 3 处）：
  - `state-base`: 非测试模式运行态根目录移除默认宿主布局路径，改为必填 `WORKRO_VM_STATE_BASE`（绝对路径且不含 `..`，未设失败关闭）
  - `key-dir`: `vm_key_path` 移除默认密钥目录路径，非测试模式改为读取 `WORKRO_INSTABOX_KEY_DIR`（未设失败关闭）；测试模式若同时设置了 `WORKRO_INSTABOX_KEY_DIR` 则禁止 `VM_TEST_KEY_DIR` 落于其下
  - `keychain-prefix`: `_vm_key_read_impl` 的 Keychain 服务名前缀改为读取 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`（未设或含非法字符时失败关闭，不内置服务名）

### 5. `vendor/legacy/scripts/lib/egress-gate.sh`
- 来源路径：`scripts/lib/egress-gate.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `agy-dispatch.sh` 与 `cursor-dispatch.sh`（`C_EGRESS_GATE`）共同 source 的云端出机门
- 脱敏改动（共 1 处）：
  - `comment`: 仓库标识格式注释中带邮箱形态的 Git SSH 示例替换为不触发邮箱形态扫描的协议说明

### 6. `vendor/legacy/scripts/legion/policy.sh`
- 来源路径：`scripts/legion/policy.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `egress-gate.sh` 与 `instabox-api.sh` 共同 source 的仓库策略与上云清单判定库
- 脱敏改动（共 3 处）：
  - `function`: `_policy_file` 移除默认指向旧私有策略文件的相对路径，改为按 `LEGION_REPO_POLICY` -> `CONSOLE_REPO_POLICY` -> `WORKRO_REPO_POLICY` 读取（均未设时由调用方按 `local_only=true` 失败关闭）
  - `comment`: 上云清单位置注释由旧宿主目录默认路径改为说明 `LEGION_CLOUD_LANE_FILE` 与 `WORKRO_CLOUD_LANE_FILE`
  - `function`: `repo_slug_listed` 缺省上云清单路径由宿主目录默认路径改为 `WORKRO_CLOUD_LANE_FILE`（未设时按 `not_listed` 失败关闭）

### 7. `vendor/legacy/scripts/vm/lease.sh`
- 来源路径：`scripts/vm/lease.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：入口二（VM 账户槽位租约管理、建机/删机与释放）
- 脱敏改动（共 1 处）：
  - `state-check`: 所有 `vm_state_dir` / `lease_root` / `vm_shared_path` 调用方均先校验返回码与非空再拼路径，入口子命令（`list` / `cap` / `delete`）前置一次性校验并在 `WORKRO_VM_STATE_BASE` 未设/非法时直接非零退出

### 8. `vendor/legacy/scripts/vm/instabox-api.sh`
- 来源路径：`scripts/vm/instabox-api.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `lease.sh` source 的 Instabox HTTP API 调用与操作轮询层
- 脱敏改动（共 3 处）：
  - `state-base`: 非测试模式运行态根目录移除默认宿主布局路径，改为必填 `WORKRO_VM_STATE_BASE`（非根目录的绝对路径且不含 `..`，未设或非法时失败关闭）
  - `key-dir`: `vm_key_path` 移除默认密钥目录路径，非测试模式改为读取 `WORKRO_INSTABOX_KEY_DIR`（未设失败关闭）；测试模式若同时设置了 `WORKRO_INSTABOX_KEY_DIR` 则禁止 `VM_TEST_KEY_DIR` 落于其下
  - `keychain-prefix`: `_vm_key_read_impl` 的 Keychain 服务名前缀改为读取 `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`（未设或含非法字符时失败关闭，不内置服务名）

### 9. `vendor/legacy/scripts/console/instabox-tiers.json`
- 来源路径：`scripts/console/instabox-tiers.json`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：由 `lease.sh`（`lease_effective_cap`）读取的公开 Instabox 档次上限表
- 脱敏改动（共 0 处）：无

### 10. `vendor/legacy/scripts/cloud/cursor-dispatch.sh`
- 来源路径：`scripts/cloud/cursor-dispatch.sh`
- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`
- 角色：入口三（Cursor 云端代理派发；复用已收录的 `prompt-tail.md`、`egress-gate.sh`、`policy.sh`，内置密钥形态正则；退出码：`0` 成功、`2` 环境错误或未设密钥文件路径、`3` 额度/计费类拒绝、`4` 认证失败、`5` 其他 HTTP 非 2xx、`6` 非 JSON、`7` 缺代理 id、`8` 限流 429、`9` 网络错误、`64` 用法或参数/任务书校验错、`65` 命中密钥形态或含本机密钥、`66` 出机门拒绝）
- 脱敏改动（共 6 处）：
  - `comment`: 文件头环境影响说明移除由 `HOME` 推导默认密钥文件与登记簿路径的表述，改为说明由 `WORKRO_CURSOR_API_KEY_FILE`（未设失败关闭）、`WORKRO_CONSOLE_STATE_DIR`（未设跳过可选登记）及出机门策略环境变量提供配置
  - `constant`: 硬编码的 Cursor API 密钥文件路径常量替换为 `WORKRO_CURSOR_API_KEY_FILE`（未设为空，读取时失败关闭）
  - `constant`: 硬编码的控制台状态目录常量替换为 `WORKRO_CONSOLE_STATE_DIR`（无默认值，未设时跳过可选登记并告警）
  - `constant`: 写死的仓策略路径、上云清单路径及私有仓库/绝对路径必填键列表分别替换为 `WORKRO_REPO_POLICY`、`WORKRO_CLOUD_LANE_FILE`、`WORKRO_POLICY_REQUIRED`（未设时由出机门失败关闭）
  - `secret-regex`: 内置 `_C_SECRET_LB` 与 `_C_SECRET_RE` 密钥形态正则，移除对已删除 `vmrun.sh` 的静态读取依赖
  - `function`: 嵌入 Python 的 `read_key` 在 `_CD_KEY_FILE`（来自 `WORKRO_CURSOR_API_KEY_FILE`）未设、非当前用户拥有的 `0600` 普通文件或为符号链接时直接以退出码 `2` 失败关闭（不回退默认路径，不打印路径或密钥）

### 11. `vendor/legacy/scripts/vm/suite-entry.sh`
- 来源路径：本仓新增（紧邻已收录的 `vendor/legacy/scripts/vm/lease.sh`，只从本目录加载该辅助脚本）
- 角色：Workro 远端完整测试套件入口（`--tarball <tar> --suite-cmd <cmd> [--timeout <秒>]`，须设 `WORKRO_VM_SSH_KEY` 与 `WORKRO_VM_REPO`，非测试模式须设 `WORKRO_VM_STATE_BASE`；`VM_STATE` 与辅助脚本同规则，非测试模式只接受 `WORKRO_VM_STATE_BASE` 之下）；单一占位、同一时刻一台 VM；建机前先写保留标记，仅删机经服务端确认后删除，有标记的占位不自动回收；清理时忽略 INT/TERM/HUP、删机只尝试一次；建机与查机前过辅助脚本的 `vm_repo_guard`，删机前过 `vm_cleanup_guard`；在子进程内覆盖辅助脚本的 `vm_call`、`vm_mutate`、`vm_wait_op` 与 `_lease_create_cleanup`（不改辅助脚本文件；辅助脚本缺任一被覆盖函数即退出 30）：本次运行中任一请求得到 401/403/429 后不再发送任何请求（含清理删机），保留标记、说明机器留给服务端到期删除并退出 33；5xx 与网络错误不重发（删机遇 409 冲突后的那一次重试也受同一规则约束）；建机操作判 failed 时辅助脚本自己的善后不删机，只由入口清理删机一次；每次调用辅助脚本前清掉操作者环境中除配置类外的全部 `VM_*` 并钉住轮询与时限参数；仅测试用的 `WORKRO_SUITE_TEST_ONLY_LEASE_SH` 只在 `VM_TEST_API` 是辅助脚本接受的回环测试通道（`http://127.0.0.1:端口` 或 `http://localhost:端口`）时生效，否则退出 64；服务端到期删机 `deleteAfterSeconds` 取 `--timeout + 600` 为下限、86400 为上限（操作者的 `VM_DELETE_AFTER` 低于下限抬到下限），`--timeout` 因此至多 85800，超出以 64 拒绝；服务端报告的主机与机器 id 相同时以 32 拒绝；辅助脚本 stderr 整份脱敏（含账户名）后输出，远端 stderr 跨读块的标记也会脱敏；建机被确认拒绝或未发送时清除标记并退出 30，这是唯一不经删机即可清除标记的情况；远端要求带 tarfile data 过滤器的 Python；退出码：套件自身退出码、`30` 占位/租约/建机失败或缺 `WORKRO_VM_REPO` / `WORKRO_VM_STATE_BASE`、`VM_STATE` 越界、`31` 上传失败、`32` 远端准备失败或套件码与基础设施码相同、`33` 删机未确认或因 401/403/429 退避未删机、`64` 用法错、`124` 超时（含建机轮询自身发现时限到期）、`129/130/143` 信号
- 脱敏改动（共 1 处）：
  - `state-base`: 非测试模式状态根目录改为必填 `WORKRO_VM_STATE_BASE`（非根目录的绝对路径且不含 `..`，未设或非法以 `30` 拒绝）

### 12. `vendor/legacy/scripts/vm/provider.sh`
- 来源路径：`scripts/vm/provider.sh`
- 角色：VM 服务商统一接口分发器（`--list` 与 `<provider> <action>` 分发、注册表目录防符号链接校验、改动/使用机器前经同仓 `../legion/policy.sh` 做 `PROVIDER_REPO` 出机门硬拦截，失败即关闭）
- 脱敏改动（共 2 处）：
  - `env-name`: 覆盖注册表目录的环境变量改名为 `WORKRO_VM_PROVIDERS_DIR`，并强制拒绝非绝对路径、`..` 与符号链接目录
  - `symlink-guard`: 枚举与分发服务商脚本及加载 `policy.sh` 时拒绝符号链接

### 13. `vendor/legacy/scripts/vm/providers/instabox.sh`
- 来源路径：`scripts/vm/providers/instabox.sh`
- 角色：Instabox 服务商实现（复用同仓 `lease.sh` 与 `instabox-api.sh`，提供 `accounts` / `caps` / `create` / `exec` / `exec-stdin` / `exec-json` / `job-*` / `push` / `pull` / `delete` / `list` / `slots` / `cost` 与零 Secrets/Vault 建后核对）
- 脱敏改动（共 3 处）：
  - `env-name`: CLI 路径覆盖变量改名为 `WORKRO_INSTABOX_BIN`（缺省 `instabox`）
  - `state-check`: `ib_wl_dir` / `ib_account_of` / `caps` / `delete` / `cost` 均先校验 `vm_state_dir` / `vm_shared_path` 返回码与非空再拼路径
  - `comments`: 清理私有网关与宿主专有名称，不引入私有主机名、邮箱、账户名或家目录路径

### 14. `vendor/legacy/scripts/vm/free-breaker.sh`
- 来源路径：`scripts/vm/free-breaker.sh`
- 角色：免费档 VM 连续环境快败熔断公共库（复用同仓 `lease.sh` 的 `_lease_lock` / `_lease_unlock`，提供 `free_breaker_classify_create` / `free_breaker_check` / `free_breaker_record_env_fail` / `free_breaker_reset`）
- 脱敏改动（共 0 处）：无（原本即无私有主机名、邮箱、账户名或硬编码路径）

### 15. `vendor/legacy/scripts/vm/writer-setup.sh`
- 来源路径：`scripts/vm/writer-setup.sh`
- 角色：与服务商无关的 VM 写者镜像准备脚本（钉版本安装 CLI，拒绝未钉版本安装）
- 脱敏改动（共 1 处）：
  - `env-name`: 测试/覆写路径变量改名为 `WORKRO_PI_BIN` 与 `WORKRO_NPM_BIN`

### 16. `vendor/legacy/scripts/codex-utils.sh`
- 来源路径：`scripts/codex-utils.sh`
- 角色：共享工具函数（`strip_secrets` / `glob_to_regex` 等），由 `grok-cli/runner.sh` 按相对路径 `../codex-utils.sh` source
- 脱敏改动（共 0 处）：无

### 17. `vendor/legacy/scripts/codex-cli/stall-watch.sh`
- 来源路径：`scripts/codex-cli/stall-watch.sh`
- 角色：CLI runner 的事件文件 mtime 停滞监控守护脚本，由 `grok-cli/runner.sh` 按相对路径 `../codex-cli/stall-watch.sh` 调用
- 脱敏改动（共 0 处）：无

### 18. `vendor/legacy/scripts/codex-cli/schema-strict-check.sh`
- 来源路径：`scripts/codex-cli/schema-strict-check.sh`
- 角色：Structured Outputs JSON Schema 严格校验工具，由 `grok-cli/runner.sh` 按相对路径 `../codex-cli/schema-strict-check.sh` 调用
- 脱敏改动（共 0 处）：无

### 19. `vendor/legacy/scripts/grok-cli/grok-home.sh`
- 来源路径：`scripts/grok-cli/grok-home.sh`
- 角色：私有 `GROK_HOME` 构造与凭据副本隔离库（去除刷新令牌、渲染 `sandbox.toml`、令牌泄漏扫描、隔离 `GH_ENV`）
- 脱敏改动（共 1 处）：
  - `auth-source`: `gh_src_auth` 移除 `$HOME/.grok/auth.json` 默认回退，改为必填 `GROK_AUTH_SOURCE`（绝对路径且不含 `..`，未设失败关闭）

### 20. `vendor/legacy/scripts/grok-cli/sandbox.toml.template`
- 来源路径：`scripts/grok-cli/sandbox.toml.template`
- 角色：`grok-runner` 与 `grok-runner-ro` 沙箱配置模板（`minimal` 基底）
- 脱敏改动（共 1 处）：
  - `private-paths`: 移除宿主专有目录名与旧布局注释

### 21. `vendor/legacy/scripts/grok-cli/install-sandbox.sh`
- 来源路径：`scripts/grok-cli/install-sandbox.sh`
- 角色：渲染并校验/安装 `sandbox.toml` 模板
- 脱敏改动（共 1 处）：
  - `paths`: 目标、临时目录与备份目录改为显式环境变量 `WORKRO_GROK_SANDBOX_DEST`、`WORKRO_GROK_SANDBOX_TMP`、`WORKRO_GROK_BACKUP_DIR`（非根目录绝对路径且不含 `..`，未设以 `22` 失败关闭）

### 22. `vendor/legacy/scripts/grok-cli/review-schema.json`
- 来源路径：`scripts/grok-cli/review-schema.json`
- 角色：审查结论 JSON Schema（`additionalProperties: false`）
- 脱敏改动（共 0 处）：无

### 23. `vendor/legacy/scripts/grok-cli/review-schema.jq`
- 来源路径：`scripts/grok-cli/review-schema.jq`
- 角色：审查结论本地 `jq` 逐项复核脚本
- 脱敏改动（共 0 处）：无

### 24. `vendor/legacy/scripts/grok-cli/audit.sh`
- 来源路径：`scripts/grok-cli/audit.sh`
- 角色：Grok 只读审计门（`review` / `challenge`；隔离副本、私有 `GROK_HOME`、`review-schema.jq` 复核）
- 脱敏改动（共 4 处）：
  - `comment`: 移除私有网关专有名称
  - `model-and-versions`: 移除 `../models.conf` 与本地版本文件隐式回退，改为显式环境变量 `GROK_AUDIT_MODEL` 及 `GROK_AUDIT_VERSIONS` / `WORKRO_GROK_AUDIT_VERSIONS_FILE`（未设失败关闭）
  - `sandbox-check`: 移除对 `$HOME/.grok/sandbox.toml` 的直接读取，改为校验同目录模板 `sandbox.toml.template`
  - `run-base`: 运行根目录改为必填 `WORKRO_GROK_AUDIT_BASE`（非根目录绝对路径且不含 `..`，未设以 `22` 失败关闭）

### 25. `vendor/legacy/scripts/grok-cli/runner.sh`
- 来源路径：`scripts/grok-cli/runner.sh`
- 角色：Grok CLI 无头两阶段驱动与三层 cross-check（保持对 `../codex-utils.sh`、`../codex-cli/stall-watch.sh`、`../codex-cli/schema-strict-check.sh`、`./grok-home.sh`、`./sandbox.toml.template` 的相对路径解析）
- 脱敏改动（共 1 处）：
  - `cache-root`: 锁与控制面缓存根目录改为必填 `WORKRO_GROK_RUNNER_CACHE`（非根目录绝对路径且不含 `..`，未设以 `22` 失败关闭）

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
| `WORKRO_REMOTE_LOCAL_GIT_EMAIL` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发，远端未配时失败关闭 | `--host` 转发时映射为远端 `WORKRO_LOCAL_GIT_EMAIL`（如 `workro-bot+remote` 合成标识） |
| `WORKRO_REMOTE_POLICY_REQUIRED` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发 | `--host` 转发时映射为远端 `WORKRO_POLICY_REQUIRED`（如 `org-a/repo-1 org-a/repo-2`） |
| `WORKRO_REMOTE_ATTACHED_REPOS` | `agy-dispatch.sh`（`host_forward`） | 可选（可设为空串 `""`）；未设时不转发 | `--host` 转发时映射为远端 `WORKRO_ATTACHED_REPOS`（如 `org-a/repo-a org-a/repo-b`） |
| `WORKRO_REMOTE_SSH_REMOTE_PREFIX` | `agy-dispatch.sh`（`host_forward`） | 可选；未设时不转发 | `--host` 转发时映射为远端 `WORKRO_SSH_REMOTE_PREFIX`（如 `ssh://git-host.example/`） |
| `WORKRO_REPO_POLICY` | `agy-dispatch.sh`、`cursor-dispatch.sh`、`policy.sh` | 派发出机门 / 仓守卫校验时必填；未设时按 `policy_unavailable` / `local_only=true` 失败关闭 | 运维侧仓库策略 JSON 文件路径 |
| `WORKRO_CLOUD_LANE_FILE` | `agy-dispatch.sh`、`cursor-dispatch.sh`、`policy.sh` | 派发出机门 / 仓守卫校验时必填；未设时按 `lane_unavailable` / `not_listed` 失败关闭 | 运维侧允许上云仓库清单文件路径 |
| `WORKRO_POLICY_REQUIRED` | `agy-dispatch.sh`、`cursor-dispatch.sh` | 可选（空串表示不额外要求必含键） | 空格分隔的策略文件必含条目键（如 `owner/name`） |
| `WORKRO_CURSOR_API_KEY_FILE` | `cursor-dispatch.sh` | 派发校验（含 `--dry-run`）与 Cursor API 鉴权请求必填；须为当前用户拥有的 `0600` 普通文件，未设或不合规时失败关闭（退出 `2`） | Cursor API 密钥文件路径（如 `/opt/workro/cursor-api-key`），脚本绝不打印密钥或其路径 |
| `WORKRO_ATTACHED_REPOS` | `agy-dispatch.sh`（`--where cloud`） | 云端模式派发时必须显式设置（无附加仓时可设为空串 `""`）；未设则失败关闭 | 空格分隔的已挂载仓库列表（如 `owner/repo-a owner/repo-b`） |
| `WORKRO_LOCAL_GIT_EMAIL` | `agy-dispatch.sh`（`--where local`） | 本机执行模式建克隆时必填；未设则失败关闭 | 本机独占克隆中配置的 `git config user.email` |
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

## 行为变更（相对来源基线）

相对来源提交的原样逻辑，下列三处是行为修正：

1. `cursor-dispatch.sh`：HTTP 200 的任一成功字段（含 `id`、`target.url`）若含本机密钥原文或其 Basic 编码，在写入结果文件、进入 shell 变量、打到标准输出或交给登记器之前，按畸形响应退出 `7`。比对只在已经读到密钥的 Python 步骤内完成，密钥不进 argv、不进 shell 变量。
2. `cursor-dispatch.sh`：先按 HTTP 状态决定退出码（`401`/`403` 为 `4`，`429` 为 `8`），额度关键字只用于其余状态。因此 `429` 且正文为 `rate_limit_exceeded` 退出 `8`，`401` 且正文含 `usage` 退出 `4`；其余状态上的额度拒绝仍退出 `3`。
3. `cursor-dispatch.sh`：HTTP 非 2xx 失败只输出 HTTP 状态码与去首尾空白后的服务端错误码（仅当其完全匹配 `[A-Za-z0-9_.-]{1,64}` 且不含本机密钥时原样输出，否则固定输出 `unknown`），不再输出任何 `message`/`detail`/`details`/`error_description` 正文；额度/计费分类只依据 HTTP 状态码与去首尾空白后的错误码（不扫描消息正文，消息含 `usage` 的 400 仍退出 `5`）；收到 HTTP 状态前的网络/套接字异常（退出 `9`）只输出固定诊断文本，不输出异常正文。
