# Workro 运维排障指南

面向日常运维：按原因码快速定位并修正配置或流程。路径与账号均为占位符；行为以当前 `main` 代码为准。批量 `--task-spec` 字段见 [run-batches.md](run-batches.md)，`limits.json` 在途上限与配置样例见 [quickstart.md](quickstart.md)。

## 1. 按原因码排障

| 原因码 / 退出码 | 含义 | 查哪里 | 怎么改 |
|---|---|---|---|
| `invalid_lanes_config` | `lanes.json` 不合规（违反 `schema.LANES`、`stages` 约束非法、JSON 损坏或符号链接等）时**直接失败关闭**（`bin/workro-run` 在 `preflight` 停止，`workro route` 与 `exec_local` 同步拒派）；仅 `stopped`/`forbidden` 通道允许将 `entry`/`submit_point`/`reject_codes`/`probe` 设为 `null` | `bin/workro-run` 预检 stderr、`workro route` 的 `excluded`、`WORKRO_CONFIG_DIR/lanes.json` | 补齐活/未探针通道的非空 `id`/`agent`/`placement`/`entry`/`submit_point`/`probe` 与不含 `0` 的唯一 `reject_codes`；停用/禁用通道保留键（可为 `null`，不可为 `""`/`[]`）并修复非法 `stages` 或符号链接 |
| `invalid_launch_model` / `route_launch_model_mismatch` | `ratings[].launch_model` 不满足形态约束、含 `fast`/保留名/命中 `disabled_models`；或派发期与已记账 `route` 事件的 `launch_model` 不一致/存在同条件歧义 | `bin/workro-run` 预检 stderr、`WORKRO_CONFIG_DIR/routing.json`、`<state_dir>/ledger.jsonl` | 按第 5 节修正为 `group/<id>` 或 `<model>-<suffix>` / `<model>`；路由后修改了配置则恢复一致或重路由 |
| `rated_model_not_in_catalog` / `rated_lane_not_live` / `repo_local_only_no_local_lane` | 启动只读预检失败：已评级 `model` 不在 `catalog/model-info.json`、对应 `agent` 无 `live` 通道，或 `local_only` 仓仅有非本机已评级 `live` 通道 | `bin/workro-run` 预检 stderr、`routing.json`、`lanes.json`、`repo-policy.json` | 按第 5.3 节修正目录型号、启用 `live` 通道，或双侧配置 `repo-policy.json` 与 legacy 策略 |
| `local_only` / `lane_not_live` / `key_not_allowed` | 非本机候选被出机门拦截、通道未 `live` 或缺少非空字段、或非 `direct`/非受信任 `oauth` 通道未获网关 `key_allow` 放行 | `repo-policy.json`、legacy 策略、`lanes.json`、`config.json`、`keyallow-map.json` | 核对第 2 节出机自检清单：双侧 `"local_only": false` 并重算 `sha256`、设 `"status": "live"`，或补齐网关映射 |
| `capacity_source_missing` / `capacity_source_not_executable` | 账号余量读数缺少可执行 `WORKRO_CAPACITY_SCRIPT`（且未配 `gateway_snapshot` 回退）时失败关闭；本机饱和度检查仅读 worker/进程数 | `WORKRO_CAPACITY_SCRIPT`、目标脚本权限、`WORKRO_CONFIG_DIR/config.json` | 设置可执行的 `WORKRO_CAPACITY_SCRIPT`（或配置 `gateway_cmd`），确认普通文件与执行位后重试 |
| `catalog_parse_failed` / `agent_command_missing` | `workro doctor` 发现网关 `groups` 输出解析失败或存在降级成员/分组，或本机 `live` 通道缺少所需代理 CLI / `orca` | `workro doctor` JSON findings、`config.json`、`PATH` | 核查 `<gateway_cmd> groups` 输出格式；在宿主机 `PATH` 或 `local-exec.json` 补齐缺失的可执行文件（见第 2.2 节） |
| `shared_git_dir` | `accept` 或 `open-pr` 校验工作树 git 隔离失败（符号链接 `.git`、未验证共享目录、`alternates` 或 `tip` 不可达） | `local-exec.json` 的 `repos`、`<state_dir>/worktrees/`、账本 `submit`/`receipt` | 消除符号链接与异常 `alternates`，确认指向真实仓路径后重新派发 |
| `unknown_submitted` | 派发已过提交点但结果不明，节点与槽位被锁定 | `workro status`、`<state_dir>/ledger.jsonl`、远端/本机终端 | **严禁再次 `dispatch` 同一节点**；先人工核实远端/本机执行状态后再处置 |
| `git_push_failed` | `open-pr` 推分支失败（远端拒绝、认证失败或凭据助手配置错误） | `local-exec.json` 的 `repo_push_urls`/`push_credential`、stderr 脱敏详情 | 核对主机匹配与助手可执行；系统钥匙串见第 3 节；修好后可直接重跑 `open-pr` |
| 远端 `collect` 退出码 `20` / `24` | `20` 为 `needs_human`（提问 `CLOUD_ASK.md`、卡住或越界）；`24` 为 `ref_scope_or_snapshot`（派前引用快照缺失或远端引用范围核查失败）；均记可重收 `backpressure` 且保留原终端绑定 | stderr 脱敏 `reason`、`CLOUD_ASK.md`、远端终端与引用列表 | **只重收，切勿重新 `dispatch`**；人工处理后运行 `workro collect <node>` 或以原 `--run-id`/`--state-dir` 重跑 `bin/workro-run` |
| `remote_a_requires_agy` / `agy_native_cloud_requires_agy` | `remote-a` 仅允许 `agy` 及已启用 `orca` 的 `codex`/`grok`；`agy_native_cloud` 仅允许 `agy` | `workro route` 的 `excluded`、`workro dispatch` 的 `reason` | 改路由至合法落点，或为 `remote-a` 的 `codex`/`grok` 配置合法 `orca` 块（见第 6.5 节） |
| `remote_a_orca_unconfigured` / `orca_submit_unknown` | `remote-a` 的 `codex`/`grok` 需在 `local-exec.json` 合法配置顶层 `orca` 块且显式 `"enabled": true`；`worker-start` 超时/不确定时记终态失败 `orca_submit_unknown:env=<env>` 并释放槽位 | `local-exec.json` 的 `orca` 块、`workro doctor` findings、远端 `orca orchestration worker-list` | 启用时补齐第 6.5 节 `orca` 块；遇 `orca_submit_unknown` 先查远端残留 worker 并按需停止/释放后再 `--retry-failed` |
| `remote_oauth_account_unmapped` / `remote_oauth_pending_unconfirmed` / `remote_oauth_account_select_failed` | `remote-a` Codex OAuth 通道缺少账号映射、前一次待确认 OAuth 绑定尚未核实，或远端账号切换失败 | `local-exec.json` 的 `orca.oauth_remote_accounts`/`oauth_select_ssh_host`、`WORKRO_CONFIG_DIR/.remote-orca-oauth-pending-<env>.json`（默认 `~/.config/workro`） | 补齐账号映射、先核查并清理未确认的远端 worker，再重试派发（见第 6.5 节） |
| `codex_cloud_non_neutral_commit_identity` / `codex_cloud_identity_check_failed` | `codex_cloud` 推送后逐提交身份复核发现非中性作者/提交者，或无法拉取/核验提交身份（失败关闭） | `<state_dir>/ledger.jsonl`、`local-exec.json` 的 `remote_dispatch_by_lane["codex-cloud"].worker_identity` | 检查 `worker_identity` 配置与远端分支 `base..tip` 提交身份，修正后重新派发（见第 8 节） |
| `remote_dispatch_quota_low` | 派发脚本派前退出码 `3`（额度低于阈值）且远端无分支；通道挂起至重置时间 | `WORKRO_CONFIG_DIR/quota-holds.json`、`workro route` 的 `excluded` | 等待重置自动恢复，或改用其他通道；提前解除可删除 `quota-holds.json` |
| `remote_host_changed` | `collect_remote` 发现当前 `local-exec.json` 解析出的主机绑定与账本 `submit` 不一致（含无 `host` ↔ 有 `host` 互改），零写入拒收 | `local-exec.json` 的 `remote_dispatch`/`remote_dispatch_by_lane` 与账本 `submit.reason` | 恢复派发时的原 `host`（或无 `host`）配置后再运行 `workro collect <node>`（见第 6.2 节） |
| `invalid_verdict_schema` | 审查裁决 JSON 不满足严格 5 键（`repo`/`base`/`tip`/`diff_sha256`/`verdict`）或格式不符 | `<state_dir>/verdicts/...`、`accept` 输出的 `detail` | 修正或重跑审查节点，确保 5 键完整且与写者 `base`/`tip` 一致 |
| `local_host_load` / `local_host_memory` | 本机 1 分钟负载超 `local_host_load_max`（或读取失败），或 macOS 内存压力为严重（`4`，仅设 `local_host_load_max` 时检查） | `workro route` 的 `excluded`、`limits.json`、`sysctl -n kern.memorystatus_vm_pressure_level` | 路由自动优先其他合规落点；仅剩本机通道时 `bin/workro-run` 在期限内等待重试 |
| `workro_inflight_cap` / `invalid threshold in limits.json` | 在途派发数触及 `limits.json` 总量或分位点上限（零写入拒派，驱动按期限等待重试），或 `limits.json` 阈值/`plane_caps` 畸形失败关闭 | `workro status`、`WORKRO_CONFIG_DIR/limits.json`、`bin/workro-run` stderr | 等待现有在途任务完成或按 [quickstart.md](quickstart.md) 第 2 节修正 `limits.json` 与 `plane_caps` |
| `cursor_cloud_*` / `cursor_stale_head` / `cursor_out_of_scope` | `cursor_cloud` 限流（退出码 `8`，上限 3 次）、网络异常（退出码 `9` 记 `unknown_submitted`）、回收超时（`124` 可重收）或临时裸仓预检失败 | `<state_dir>/ledger.jsonl`、`workro collect <node>` 输出 | 退出码与处置规则统一见第 7.3 节 |

> 说明：执行 `workro go --stop` 后，该运行的驱动不再启动新的写手或审查员，已在运行的照常继续；进程已退出而记录仍为 `running`/`waiting` 时，下次扫描记为 `stop_requested`。

## 2. 配置自检清单与次级主机 `doctor`

### 2.1 任务落不到非本机通道时的 5 项自检

1. **通道未标为 `live`**：`lanes.json` 中目标非本机通道仍为 `entry_present_unprobed`/`stopped`/`forbidden`，或 `paused: true`，或缺少非空 `probe`/合法 `reject_codes`，路由会以 `lane_not_live`/`lane_forbidden`/`lane_paused` 跳过。
2. **任一策略文件仍是 `local_only`**：`repo-policy.json` 与所指 legacy 文件未同时显式写 `"local_only": false`（且 `repo_class` 为 `"normal"` 或省略）、`sha256` 校验失败，或 `stages[].placement_constraint` 为 `local_only`，都会锁死本机。
3. **通道 `key` 类型配错**：直连通道须设 `"key": "direct"`；`codex` 在 `local`/`codex_cloud`/`remote-a` 的 OAuth 通道设 `"key": "oauth"`（免走网关 `key_allow`）；其余 `"gateway"` 通道须配置 `config.json` 与 `keyallow-map.json`。
4. **模型名未命中目录或 CLI 清单**：目录预检与 `key_allow` 核对 `ratings[].model`（目录 ID），传给 CLI `--model` 的是 `launch_model`（省略时回退 `model`），详见第 5 节。
5. **容量读数或映射缺失**：未配置 `WORKRO_CAPACITY_SCRIPT`（且无有效 `gateway_snapshot` 配置）时 `workro route` 失败关闭报 `capacity_source_missing`；缺 `readings-map.json` 会使账号组落为 `"unknown"`（`account_reading_missing`）；另需核对 `agent_placement_bans` 与 `denied_placements`。

### 2.2 次级主机与常规 `workro doctor`

`workro doctor` 是只读配置体检入口，输出 `{"ok": bool, "findings": [...]}`，不修改任何文件：

- **常规校验项**：核验 `routing.json`（含 `native_cloud_local_ban`、`paid_accounts`）、`repo-policy.json`（含 `sha256` 封口与 legacy 合并）、`config.json`（含 `gateway_cmd`/`gateway_prefix`/`vm_provider_cmd`/`legacy_repo_policy_path`）、`local-exec.json`（含 `remote_suite` 与 `vm_verify_commands`）、`limits.json`（`plane_caps`）、本机 `live` 通道所需代理 CLI 与 `orca`（`agent_command_missing`）、`grok-vm` 前置项、以及默认网关目录解析健康（`catalog_parse_failed`，仅在 `gateway_cmd` 已配置且本机可执行时运行，缺映射检查保留在 `workro doctor --gateway`）。
- **次级 / 远端主机行为**：在仅用于部署或只跑部分角色的次级主机上，先运行 `workro doctor --start-check` 确认启动钉扎生效（`enforced: true`）；常规 `workro doctor` 对缺失的可选配置文件（如 `repo-policy.json`、`config.json`、`local-exec.json`）及未安装的 `gateway_cmd` 保持静默，对存在但损坏/未封口/非法的文件严格失败关闭。配合 `--probe` 可只读执行通道探针。

### 2.3 验收分组 `verify_groups`、批量规格与在途上限

- **`verify_groups` 隔离（`accept-policy.json`）**：除扁平 `verify_commands` 外，可在 `repos.<owner/name>.verify_groups` 配置二维命令列表（每组为一个非空命令列表）。`exec_local.accept_remote_writer` 会从已钉扎的 `accept-policy.json` 透传 `verify_groups` 给 `accept_remote.guard_remote_snapshot`，每组命令在各自独立的全新临时 `HOME` 中执行并在结束后清理，避免跨组测试缓存或状态互串；未配置时沿用既有 `verify_commands`。
- **批量 `--task-spec` 与 `data_level`**：完整字段、依赖调度与 `--implement-placement` 见 [run-batches.md](run-batches.md)。
- **`limits.json` 并发上限与负载门控**：`plane_caps`、`max_inflight_dispatches`、`max_inflight_dispatches_by_placement` 与 4 核主机 5 写者参考见 [quickstart.md](quickstart.md) 第 2 节；另可在 `limits.json` 配置 `local_host_load_max`（`{"value": {"writer": <正数>, "review": <正数>}}`）在路由期限制本机 1 分钟负载及 macOS 严重内存压力。

## 3. 系统钥匙串（OS Keychain）下的 `push_credential` 注意事项

`workro open-pr` 与 `bin/workro-run` 执行 `git push`/`git ls-remote` 时强制使用隔离临时 `HOME`，且 `accept.py` 禁止将 `HOME` 放入 `push_credential.env_passthrough`。令牌存放在系统钥匙串的主机上，须在 `WORKRO_CONFIG_DIR/local-exec.json` 的 `push_credential.helper` 中以 `env HOME=<path>` 显式传入真实家目录（占位路径）：

```json
"push_credential": {
  "host": "github.com",
  "helper": "!env HOME=/path/to/real-home gh auth git-credential"
}
```

该写法通过 `workro.accept.parse_push_credential` 校验；真实钥匙串主机的端到端推送认证由本机运维实测确认。

## 4. 脱敏派发脚本（`agy-dispatch.sh`）环境变量与存放位置

仓内脱敏版 `vendor/legacy/scripts/cloud/agy-dispatch.sh`（由 `local-exec.json` 的 `remote_dispatch.script` 指向）不含任何本机路径、主机别名或邮箱字面量，缺失环境变量时失败关闭。所有真实取值只能保存在仓外 `WORKRO_CONFIG_DIR` 下的 `0600` 文件（如 `WORKRO_CONFIG_DIR/dispatch.env`），执行 `bin/workro-run` 前在当前 shell 加载（`set -a; . "$WORKRO_CONFIG_DIR/dispatch.env"; set +a`），或经 `workro.engine_checkout --exec` 自动加载（见 [quickstart.md](quickstart.md) 第 6 节）。

| 侧别 | 变量名 | 作用与未设行为 | 占位示例 |
|---|---|---|---|
| 本机侧 | `WORKRO_VENDOR_ROOT` | 本机 `vendor/legacy` 根目录；未设 `WORKRO_REMOTE_VENDOR_ROOT` 时作为 `--host` 回退，均未设则拒派 | `/path/to/workro/vendor/legacy` |
| 本机侧 | `WORKRO_REPO_POLICY` | 本机出机门读取的 legacy 策略 JSON 路径；未设报 `policy_unavailable`（退出码 `66`） | `/path/to/workro-config/legacy-repo-policy.json` |
| 本机侧 | `WORKRO_CLOUD_LANE_FILE` | 本机出机门读取的上云仓库清单路径；未设报 `lane_unavailable`（退出码 `66`） | `/path/to/workro-config/cloud-lane.md` |
| 远端转发 | `WORKRO_REMOTE_HOST` | `--host` 未传参时的远端 SSH 主机别名（`remote_dispatch` 通常显式传入 `host`） | `host-x` |
| 远端转发 | `WORKRO_REMOTE_VENDOR_ROOT` | 远端 `vendor/legacy` 根目录（优先于 `WORKRO_VENDOR_ROOT`） | `/path/to/remote-workro/vendor/legacy` |
| 远端转发 | `WORKRO_REMOTE_REPO_POLICY` | 白名单映射为远端 `WORKRO_REPO_POLICY` | `/path/to/remote-config/legacy-repo-policy.json` |
| 远端转发 | `WORKRO_REMOTE_CLOUD_LANE_FILE` | 白名单映射为远端 `WORKRO_CLOUD_LANE_FILE` | `/path/to/remote-config/cloud-lane.md` |
| 远端转发（可选） | `WORKRO_REMOTE_POLICY_REQUIRED` | 映射为远端 `WORKRO_POLICY_REQUIRED`（空格分隔必含仓键） | `owner/repo-a owner/repo-b` |

> `--where cloud` 转发还白名单支持可选的 `WORKRO_REMOTE_ATTACHED_REPOS`（无附加仓可设为 `""`）与 `WORKRO_REMOTE_SSH_REMOTE_PREFIX`；绝不透传本机凭据变量。

## 5. 评级 `model` / `launch_model`、目录预检与兜底评级

### 5.1 `model` 与 `launch_model` 分工及合法形态

- `ratings[].model`（必填）必须登记在 `catalog/model-info.json`，用于目录预检、`key_allow`、能力评级与家族校验。
- `ratings[].launch_model`（可选）是派发时实际传给工作进程 CLI `--model` 的参数（省略时回退 `model`），由 `workro.types.valid_launch_model` 限定为两种小写形态（长度上限 64，无空白/大写）：
  1. **分组形式 `group/<id>`**：`<id>` 匹配 `[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?`（如 `group/example`）。
  2. **同族后缀形式 `<model>` 或 `<model>-<suffix>`**：整串匹配 `[a-z0-9][a-z0-9.-]{1,63}`，后缀段以 `.`/`-` 分隔（如 `example-model-high`）。
- 一律拒绝任意含 `fast` 子串的值、保留词（`auto`/`fast`/`default`/`inherit`）、`disabled_models` 中的项、不匹配 `model` 前缀的值，以及派发期与账本 `route` 不一致的值（`route_launch_model_mismatch`）。

### 5.2 全链路 6 处拦截边界

| 阶段 | 校验入口 | 拒绝码 |
|---|---|---|
| 配置加载 | `route.load_config` -> `route._invalid_launch_models` | `invalid_launch_model` |
| 启动预检 | `route.preflight_lanes_config` -> `route._invalid_launch_models` | `invalid_launch_model`（零写入） |
| 路由 | `route.route` -> `route._invalid_launch_models` | `blocked("invalid_launch_model")` |
| 派发 | `dispatch._consume_route` / `exec_local.validate_dispatch` | `invalid_launch_model` / `route_launch_model_mismatch` / `submit_claim_mismatch` |
| 账本 | `ledger.validate_event` -> `types.valid_launch_model` | `LedgerError("invalid launch_model for model")` |
| 远端派发 | `remote_dispatch.execute_remote` | `invalid_launch_model` / `secret_in_argv` |

### 5.3 目录只读预检与兜底评级 `last_resort`

- **只读预检（`route.preflight_lanes_config`）**：在 `intake` 前零写入校验 `catalog/model-info.json` 与 `lanes.json`，触发 `rated_model_not_in_catalog`（先按 [model-info.md](model-info.md) 核对目录 ID，CLI 别名填 `launch_model`）、`rated_lane_not_live`（将通道探针后置 `live` 或移除未启用评级）或 `repo_local_only_no_local_lane`（启用本机 `live` 通道或双侧放行出机）。
- **兜底评级 `ratings[].last_resort`**（可选布尔，非布尔报 `invalid_routing_config`）：仅在高风险（`risk: "high"`）盲评无普通候选时介入——双席配对路由仅在基准结果 R0 为 `two_reviewer_families_unavailable` 时补第二席，单席补位路由仅在存活兄弟席位未使用 `last_resort` 且 R0 为 `no_legal_candidate` 时补位，确保两席盲评至多一席为兜底，永不作为写手或普通/安全审查。

## 6. Agy 云端（`agy_cloud` / `agy_native_cloud`）与 `remote-a` 受监督 worker（含 Codex OAuth）

### 6.1 `remote_dispatch_by_lane` 与 `worktree_by_repo`

`WORKRO_CONFIG_DIR/local-exec.json` 的可选顶层对象 `remote_dispatch_by_lane` 按通道 `id` 覆盖 `remote_dispatch`（加载时预先全量校验所有条目，含未知键或畸形值直接失败关闭）：

- 允许的 8 个键：`script`、`where`（`cloud`/`local`）、`worktree`、`worktree_by_repo`、`base`、`wait_timeout_s`（`0 < v <= 86400`）、`stall_timeout_s`（默认 `900`）与 `host`。
- **关键区别**：除 `host` 外其余键未声明时继承 `remote_dispatch`；命中 `remote_dispatch_by_lane.<lane>` 时 `host` **不继承**顶层 `remote_dispatch.host`（省略或 `null` 表示宿主机原生无 `--host` 派发）。
- `worktree` 解析优先级：`remote_dispatch_by_lane.<lane>.worktree_by_repo[repo]` > `remote_dispatch.worktree_by_repo[repo]` > 单一 `worktree`。值须为绝对路径、`path:<绝对路径>` 或 `id:<project-id>::<绝对路径>`。

### 6.2 无 `host` 派发/回收与双向主机绑定校验

- 当 `cfg["host"] is None` 时，`execute_remote` 与 `collect_remote` 调用 `agy-dispatch.sh` 均省略 `--host`，并在账本 `submit.reason` 记录 `remote_host_none`（非空 `host` 记录 `remote_host_sha256:<hex>`，`attempt_id > 1` 追加 `:attempt_task`）。
- 回收阶段双向校验绑定：有 `host` 派发后改配无 `host` 回收，或无 `host` 派发后改配/回退到有 `host` 回收，均零写入拒绝并报 `remote_host_changed`。

### 6.3 `agy_cloud` 与 `agy_native_cloud`

- **`agy_cloud`**：允许 `agy`（及 `claude`）按通道 `priority`（数值越小越优先）路由，默认在 `limits.json` 的 `placement_exec_host` 中映射到 `remote-a` 参与远端宿主机负载计数。
- **`agy_native_cloud`**：纯厂商云端落点，**仅允许 `agent: "agy"`**（其余代理排除报 `agy_native_cloud_requires_agy`）；属于 `route.PURE_VENDOR_CLOUD_PLACEMENTS`，不占用 `remote-a` 宿主机负载上限，默认在无显式通道/云平面上限时按无上限运行，并在 live-board 中独立展示为 `AGY 原生云端`。

```json
{
  "id": "agy-native-cloud",
  "agent": "agy",
  "account_lane": "agy",
  "placement": "agy_native_cloud",
  "priority": 0,
  "key": "direct",
  "status": "live",
  "entry": "/path/to/agy-dispatch.sh",
  "submit_point": "remote_dispatch_invoked",
  "reject_codes": [17, "REJECTED_PREFLIGHT"],
  "probe": "agy"
}
```

### 6.4 宿主机 `worktree` 必须为专用 Orca worktree

- 宿主机 `worktree` 选择器必须含绝对路径，且**绝不能**指向 `local-exec.json` 中 `repos["owner/name"]` 已注册的主仓目录，避免与本机工作树隔离冲突。
- 派发前会在实际执行宿主机校验该目录为 Git 根且 `AGENTS.md` 摘要匹配，否则零写入拒派（`rules_digest_unverifiable_remote_selector` / `remote_worktree_not_git` / `rules_digest_mismatch` / `remote_worktree_preflight_failed`）。`where: local` 推送或核验失败报 `remote_push_or_verify_failed`（退出码 `23`）。

### 6.5 `remote-a` 经 Orca 受监督 worker 跑 Codex / Grok 与 Codex OAuth

> 默认关闭；仅当 `WORKRO_CONFIG_DIR/local-exec.json` 顶层 `orca` 块显式设置 `"enabled": true` 时放行，否则 `route`/`doctor`/派发/回收统一失败关闭报 `remote_a_orca_unconfigured`。`remote-a` 上的 `agy` 仍走 `agy-dispatch.sh`，`claude`/`cursor` 保持排除。

`local-exec.json` 顶层 `orca` 块允许的键（未知键失败关闭）：

| 键 | 必填 / 默认 | 说明 |
|---|---|---|
| `enabled` | 必填布尔（默认 `false`） | 硬门开关；非布尔报 `invalid_orca_enabled` |
| `command` | 必填 | Orca CLI 名或绝对可执行路径（禁止 shell/解释器启动器） |
| `environment` | 必填 | 远端 Orca 环境名（禁止 `"local"`），记入 `submit` 用于回收环境绑定校验（变动报 `orca_environment_changed`） |
| `repo_selectors` / `repo_selector` | 至少一项必填 | 仓选择器（`id:<project-id>` 或 `name:<name>`）；优先 `repo_selectors[repo]` |
| `agents` | 必填 | 非空去重列表，仅限 `["codex", "grok"]` 子集 |
| `worker_identity` | 必填 | 中性提交身份 `{"name": "...", "email": "..."}`（写入 spec，不入命令行或账本） |
| `oauth_remote_accounts` | 可选 | `remote-a` Codex OAuth 账号映射 `{"acct-<6hex>": "<remote-account-id>"}`；网关通道（带 `launch_model`）完全不受影响 |
| `oauth_select_ssh_host` | 可选 | 执行远端账号切换的 SSH 主机别名（未设时回退到 `orca.environment`；当 SSH 主机别名与 `orca.environment` 不同时必须显式设置） |
| `poll_interval_s` / `timeouts` / `base` | 可选 | 轮询间隔（默认 `15`）、超时对象（`submit_s`/`poll_s`/`collect_s`/`release_s`）与默认基线 |

```json
{
  "orca": {
    "enabled": false,
    "command": "orca",
    "environment": "remote-a-env",
    "repo_selectors": { "owner/name": "id:proj-remote-demo" },
    "agents": ["codex", "grok"],
    "worker_identity": { "name": "Workro", "email": "workro@localhost" },
    "oauth_remote_accounts": { "acct-01ab23": "remote-acct-1" },
    "oauth_select_ssh_host": "host-x",
    "poll_interval_s": 15,
    "timeouts": { "submit_s": 120, "poll_s": 30, "collect_s": 5400, "release_s": 30 }
  }
}
```

- **`remote-a` Codex OAuth 串行选号与待确认绑定守卫**：当 `lanes.json` 中 `codex` 通道配为 `placement: "remote-a"`、`key: "oauth"` 时，派发先校验账号句柄已在 `orca.oauth_remote_accounts` 映射（未映射报 `remote_oauth_account_unmapped`），获取每环境文件锁（超时/失败报 `remote_oauth_select_lock_failed`），检查并核实待确认守卫 `WORKRO_CONFIG_DIR/.remote-orca-oauth-pending-<env>.json`（位于解析后的配置目录 `WORKRO_CONFIG_DIR`，默认 `~/.config/workro`；`0600`、`O_NOFOLLOW` 原子替换；损坏、缺 `dispatch_id` 或旧 worker 仍在启动/未确认时失败关闭报 `remote_oauth_pending_unconfirmed`），经 SSH 切换远端账号（失败报 `remote_oauth_account_select_failed`），启动 `worker-start` 后在锁内轮询 `worker-show` 确认绑定后才清除守卫并释放锁（绑定未确认或 `unknown_submitted` 时保留守卫阻塞后续 OAuth 派发）。
- **策略门控与回收规则**：变更 `repo-policy.json`（尤其切回 `local_only`）前须先设置云端暂停文件；回收只信任 `git ls-remote` 读出的分支 SHA（`workro report` 对远端执行报 `remote_collect_required`），完成后释放 worker；遇 `orca_submit_unknown` 先用 `orca orchestration worker-list --on <environment> --json` 核查并清理残留 worker 后再 `--retry-failed`。

## 7. Cursor 云端落点（`cursor_cloud`）

`cursor_cloud` 由 `src/workro/cursor_cloud.py` 实现，支持实现与审查节点（列在 `cursor_cloud.environments` 的通道不接审查；缺少合法 `cursor_cloud` 配置或脚本时全部 Cursor 通道不接审查）。仅允许 `agent == "cursor"`、`model` 以 `composer` 或 `grok` 开头且不含 `fast`、`data_level == "normal"` 及合法 `repo_push_urls`。

### 7.1 配置键（`local-exec.json` 顶层 `cursor_cloud`）

| 键 | 必填 / 默认 | 说明 |
|---|---|---|
| `dispatch_script` | 派发必填；回收可选 | 绝对路径常规可执行文件（禁符号链接祖先、`..` 与 shell 启动器），派发前校验 `(st_dev, st_ino)` 一致 |
| `base` | 可选 | 基线分支/引用（首次派发传核验后 `start_sha`，返工/审查传分支名） |
| `wait_timeout_s` / `poll_s` | 可选（`5400` / `15`） | 回收等待稳定头超时（`<= 86400`）与 `git ls-remote` 轮询间隔（`<= 3600`） |

### 7.2 执行隔离与临时裸仓回收

- 直接 `subprocess.run(..., shell=False)` 调用脚本，仅透传最小环境白名单（`PATH`/`HOME`/`TMPDIR`/`LANG`/`LC_*`），写前在 `<state_dir>/cursor_claims/` 独占落盘 `in-flight.json` 并用 `git ls-remote` 记录 `pre_head`，仅解析 stdout 末行 `agent=<id> branch=workro/<task> url=http(s)://...`。
- 回收在隔离环境中轮询直到连续两次看到同一非全零 SHA，拒绝等于 `pre_head` 或 `base_sha` 的陈旧头（`cursor_stale_head`），再在 `<state_dir>/cursor_scratch/`（`0700`，不可落入任何仓库内）初始化临时裸仓拉取并校验祖先关系（`cursor_head_not_descendant`）与 `owned_files`/`.git` 改动范围（`cursor_out_of_scope`）；审查节点在截止前连续两次确认裁决提交后记入 `cursor_meta`，拉取失败（`cursor_fetch_failed`）带 `retryable: true` 可重收。

### 7.3 `cursor_cloud` 退出码与原因码总览

| 阶段 / 退出码 | 原因码 | 账本与处置 |
|---|---|---|
| 配置/派前拒派 | `missing_cursor_*`、`invalid_cursor_*`、`cursor_cloud_retry_cap`、`prior_attempt_pending_claim`、`tmpdir_inside_repo`、`secret_in_argv`、`data_level_local_only` | 零写入拒派；按码修复配置、模型、残留 claim 或 `TMPDIR` |
| 启动失败 / 退出码 `8`（限流） | `cursor_cloud_exec_failed`、`cursor_cloud_rate_limit` | **仅此两类可重试**（`before_submit_point`/`backpressure`，释放 claim）；单节点限流上限 `3` 次（超限报 `cursor_cloud_retry_cap`），重试分支自动带 `-attempt-<n>` |
| 退出码 `2`–`7`、`9`、`64`–`66` 或 stdout/运行异常 | `cursor_cloud_env`(2)、`cursor_cloud_quota`(3)、`cursor_cloud_auth`(4)、`cursor_cloud_http`(5)、`cursor_cloud_not_json`(6)、`cursor_cloud_missing_id`(7)、`cursor_cloud_network`(9)、`cursor_cloud_usage`(64)、`cursor_cloud_secret_shape`(65)、`cursor_cloud_egress_gate`(66)、`cursor_cloud_nonzero_after_submit` | 一律记 **`unknown_submitted`**（`status: "needs_you"`，锁定槽位）；**严禁直接重派**，先人工核实远端代理状态 |
| 回收超时（`124`） / 审查拉取失败 | `cursor_cloud_collect_timeout`、`cursor_fetch_failed`（审查可重收） | 写可重收状态，重跑 `workro collect <node>` |
| 回收预检失败 | `cursor_stale_head`、`cursor_fetch_failed`、`cursor_head_not_descendant`、`cursor_out_of_scope`、`review_verdict_missing`、`review_unparseable` | 写终态失败回执；核查远端分支提交或换下一位审查者 |

## 8. Codex 纯云端落点（`codex_cloud`）与中性提交身份守卫

`codex_cloud`（默认看板名 `GPT 云端`）是纯厂商云端落点（`route.PURE_VENDOR_CLOUD_PLACEMENTS`），仅接收 `agent: "codex"` 且 `key: "oauth"`，支持实现与审查，默认不计入宿主机并发上限（除非在 `limits.json` 显式设置 `max_inflight_dispatches_by_lane` 或 `plane_caps.value.cloud`）。

### 8.1 配置方式（`lanes.json` 与 `local-exec.json`）

- `WORKRO_CONFIG_DIR/lanes.json` 添加 `id: "codex-cloud"`、`agent: "codex"`、`account_lane: "codex"`、`placement: "codex_cloud"`、`key: "oauth"`、`status: "live"`（探针通过后）。
- `WORKRO_CONFIG_DIR/local-exec.json` 的 `remote_dispatch_by_lane["codex-cloud"]`（未知键失败关闭报 `invalid_codex_cloud_config`）支持下列键：
  - `codex_bin`（可选，默认 `"codex"`，拒绝 shell/解释器启动器）；
  - `worktree` / `worktree_by_repo`（可选，默认回退 `repos[repo]`；须为无符号链接绝对目录，派发前校验 `origin` 精确匹配目标仓，否则报 `codex_cloud_origin_mismatch`）；
  - `env_id` / `env_id_by_repo`（可选，Codex 云端环境 ID）；
  - **隔离 `CODEX_HOME`（至少配置一种，缺失报 `missing_codex_home`，含符号链接或非法路径报 `invalid_codex_home`）**：`codex_homes`（绝对目录列表）、`account_homes`（`account_id -> 绝对目录` 映射）或成对配置的 `accounts_root` + `account_ids`；派发时子进程环境强制注入独立 `CODEX_HOME`；
  - `wait_timeout_s`（可选，`0 < v <= 86400`）、`base`（可选）；
  - `worker_identity`（可选 `{"name": "...", "email": "..."}`；未设时回退 `orca.worker_identity`，再回退 `exec_local_config` 内置默认中性 `Workro` noreply 身份；畸形报 `invalid_codex_worker_identity`）。

```json
{
  "remote_dispatch_by_lane": {
    "codex-cloud": {
      "codex_bin": "codex",
      "worktree_by_repo": { "owner/name": "/path/to/codex-cloud-worktree" },
      "env_id_by_repo": { "owner/name": "env-example-1" },
      "accounts_root": "/path/to/codex-homes",
      "account_ids": ["acct-a1", "acct-a2"],
      "worker_identity": { "name": "Workro", "email": "workro@localhost" },
      "wait_timeout_s": 5400
    }
  }
}
```

### 8.2 中性提交身份强制与推送后失败关闭核验

1. **派发指令强制**：实现任务的提示词显式要求使用配置的 `worker_identity` 作为 git `author` 与 `committer`（不写入个人邮箱或私有标识）。
2. **推送后独立核验（失败关闭）**：回收/结算阶段（`_verify_codex_cloud_commit_identity`）会在全新隔离临时仓库中拉取已推送分支，逐一检查 `base..tip` 范围内每个提交的作者与提交者姓名和邮箱：
   - 任意提交的身份与预期中性 `worker_identity` 不符，直接拒绝结算并报 `codex_cloud_non_neutral_commit_identity`；
   - 配置非法、无法拉取分支、无法解析 `base..tip` 或提交范围为空，一律失败关闭报 `codex_cloud_identity_check_failed`。
3. 派发前同样强制校验 PHI、`denied_placements` 与双侧出机策略，不允许受限仓库出机。

## 9. 安全自动合并（`automerge` v1）与网关只读快照（`gateway_snapshot`）

### 9.1 签名核验与 `automerge` v1 边界

- 运行 `python3 -m workro.signature_request --repo OWNER/REPO --pr NUMBER --head SHA --risk RISK` 核验已审查 PR 头提交签名（`signed` 退出码 `0`，`awaiting_signature` 退出码 `20`，`rejected`/`invalid_signature`/`head_moved`/`pr_not_open` 等退出码 `3`）；评论仅作通知，所有门禁独立验签。
- `src/workro/automerge.py` v1 **仅自动合并不可执行的纯文档 PR**：所有变更须为普通文件（`100644`）、位于 `docs/` 且扩展名为 `.md`/`.txt`/`.png`/`.jpg`/`.jpeg`/`.gif`/`.svg`/`.webp`，排除行为输入文件（`docs/model-info.md`、`README.md`、`CLOUD_ASK.md`）及 `accept-policy.json` 的 `high_risk_paths`；代码/脚本/测试/配置/模式变更一律报 `auto_merge_not_eligible:<reason>` 留待人工合并。
- 合并前全量测试仅经 `remote_suite.run_remote_suite` 对精确 `HEAD^{tree}` 执行（不可用时停在 `auto_merge_suite_unavailable`），合并始终使用 `gh pr merge --squash --match-head-commit`，决策全量记入账本 `type: "merge"`。

### 9.2 网关只读快照（`gateway_snapshot`）

`src/workro/gateway_snapshot.py` 从 `WORKRO_CONFIG_DIR/config.json` 读取 `gateway_argv` 或 `gateway_cmd`（禁 shell 启动器与相对路径），无 shell 执行 `quota --json`、`models` 与 `usage --csv --last <window>`（支持 `gateway_gateways`/`gateway_prefix`/`gateway_not_providers`/`gateway_channel_of`/`gateway_subscription_providers`/`gateway_usage_window`/`gateway_origin`/`gateway_timeout_s`/`gateway_max_output_bytes`）。任一源超时、非零退出、输出超限或格式畸形均失败关闭记 `status: "unknown"`，绝不报零用量或额度充足，并对邮箱脱敏。
