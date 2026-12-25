# Workro 运维排障指南

面向日常运维：按原因码快速定位并修正配置或流程。路径与账号均为占位符；行为以当前 `main` 代码为准。

## 1. 按原因码排障

| 原因码 / 退出码 | 含义 | 查哪里 | 怎么改 |
|---|---|---|---|
| `invalid_lanes_config` | `lanes.json` 不合规（违反 `schema.LANES`、`stages` 约束非法、JSON 损坏或符号链接等）时**直接失败关闭**（不再静默按 `local_only` 处理）：`bin/workro-run` 在 `preflight` 阶段即报错并于 `intake` 前停止；`workro route` 返回 `invalid_lanes_config` 并在 `excluded` 列出违规项；`dispatch` 时 `exec_local` 亦拒绝畸形 `lanes.json`。仅 `stopped`/`forbidden` 通道允许将 `entry`/`submit_point`/`reject_codes`/`probe` 设为 `null` | `bin/workro-run` 预检 stderr、`workro route` 输出的 `excluded`、`WORKRO_CONFIG_DIR/lanes.json` | 确保 `live`/`entry_present_unprobed` 通道均含非空字符串 `id`/`agent`/`placement`/`entry`/`submit_point` 与非空唯一 `reject_codes`（活通道不含 `0` 且 `probe` 非空，非停用/禁用通道 `probe` 若声明亦不得为 `null`）；`stopped`/`forbidden` 通道可将 `entry`/`submit_point`/`reject_codes`/`probe` 设为 `null`，但 `entry`/`submit_point`/`reject_codes` 键不可缺失且不可为 `""`/`[]`；同时修复非法 `stages[].placement_constraint`、多余字段、重复条目或符号链接/损坏 JSON |
| `invalid_launch_model` / `route_launch_model_mismatch` | `routing.json` 中某条评级的 `launch_model`（或账本 `route`/派发记录所带 `launch_model`）不满足 `types.valid_launch_model` 形态约束、命中 `fast` 变体/保留名/禁用表 `disabled_models`；或在 `dispatch` 阶段 `routing.json` 与已记账 `route` 事件的 `launch_model` 不一致或同条件评级存在歧义（报 `route_launch_model_mismatch`） | `bin/workro-run` 预检 stderr、`workro route` 输出的 `reason`/`excluded`、`WORKRO_CONFIG_DIR/routing.json`、`<state_dir>/ledger.jsonl` | 按第 7 节修正 `ratings[].launch_model` 为合法的 `group/<id>`（如 `group/example`）或 `<model>-<suffix>` / `<model>`（如 `example-model-high`），避开含 `fast` 的名称、保留名与 `disabled_models`；若路由后改动了 `routing.json` 导致 `route_launch_model_mismatch`，先恢复一致或重新路由后再派发 |
| `rated_model_not_in_catalog` | 目录预检（`policy.validate_routing_catalog` / `route.preflight_lanes_config`）发现 `routing.json` 中有 `ratings[].model` 未登记在 `catalog/model-info.json`，或目录文件不可读/为符号链接/损坏（报 `rated_model_not_in_catalog: catalog unavailable`），在 `intake` 前只读失败关闭 | `bin/workro-run` 预检 stderr、`WORKRO_CONFIG_DIR/routing.json`、`catalog/model-info.json` | 核对 `catalog/model-info.json` 存在、为常规文件且 JSON 合法；将违规 `ratings[].model` 改为目录已登记型号（若是 CLI 别名/后缀/网关组名，保留目录型号在 `model`、将 CLI 参数写入 `launch_model`），或按 [model-info.md](model-info.md) 流程先补录目录条目后再重跑 |
| `rated_lane_not_live` | 预检（`route.preflight_lanes_config`）发现 `routing.json` 中某条评级的 `agent` 在 `lanes.json` 中没有任何 `status: "live"` 的匹配通道（处于 `entry_present_unprobed`/`stopped`/`forbidden` 或未配置该 `agent` 的通道），在 `intake` 前失败关闭 | `bin/workro-run` 预检 stderr、`WORKRO_CONFIG_DIR/lanes.json`、`WORKRO_CONFIG_DIR/routing.json` | 经探针验证通道可用后，将该通道 `status` 改为 `"live"` 并补齐非空 `entry`/`submit_point`/`probe` 与不含 `0` 的有效 `reject_codes`；若暂不启用该 `agent`，则从 `routing.json` 移除对应 `ratings` 条目 |
| `repo_local_only_no_local_lane` | 向 `route.preflight_lanes_config` 传入目标 `repo` 时，合并 `repo-policy.json` 与 legacy 策略后该仓未放行出机（含策略缺失/损坏/未双侧放行），且所有被 `ratings` 匹配到的 `live` 通道均非 `placement: "local"` | `route.preflight_lanes_config` 返回值、`WORKRO_CONFIG_DIR/repo-policy.json`、legacy 策略文件、`lanes.json`、`routing.json` | 若该仓须锁死本机：在 `lanes.json` 启用至少一条 `placement: "local"` 的 `live` 通道并在 `routing.json` 为其 `agent` 配置评级；若该仓允许出机：在 `repo-policy.json` 与 legacy 策略中同时设 `"local_only": false`（且 `repo_class` 为 `"normal"` 或省略）并重算 `sha256` |
| `local_only` | 非本机候选被出机门拦截（`data_level != normal`、策略未双侧显式放行或 `repo-policy.json` 校验失败、阶段 `placement_constraint` 为 `local_only`、或 `work_kinds` 含 `host_verify`；注意：`lanes.json` 畸形现报 `invalid_lanes_config`，不再表现为 `local_only`） | `repo-policy.json`、所指 legacy 策略文件、`lanes.json` 对应 `stages`、`--data-level` 与 `--task-spec` 中的 `data_level` | 仅对允许出机的 `normal` 仓在 `repo-policy.json` 与 legacy 策略里同时设 `"local_only": false`（且 `repo_class` 为 `"normal"` 或省略）并重算 `sha256`；确认目标阶段及任务 `data_level` 不是 `local_only` |
| `lane_not_live` | 通道未处于可路由状态：`status != "live"`（如 `entry_present_unprobed` 或 `stopped`），或缺少非空 `id`/`placement`/`entry`/`submit_point`/`probe`，或 `reject_codes` 含 `0`/非法（`forbidden` 通道另报 `lane_forbidden`） | `WORKRO_CONFIG_DIR/lanes.json` 对应通道条目 | 经探针确认可用后将该通道 `status` 改为 `"live"`，并保证 `entry`/`submit_point`/`probe` 非空且 `reject_codes` 为非空不含 `0` 的有效列表 |
| `key_not_allowed` | 通道 `key` 非 `"direct"`，但网关 `key_allow` 未放行该 `(key, account, model)` 或网关配置缺失/失败关闭 | `lanes.json`（`key`）、`config.json`（`gateway_cmd`/`gateway_prefix`）、`keyallow-map.json`、网关 `<gateway_cmd> groups` 输出 | 直连/无网关通道改 `"key": "direct"`；走网关通道则补齐 `config.json` 与 `keyallow-map.json` 并确认模型带匹配 `gateway_prefix` 且被网关服务 |
| `capacity_source_missing` / `capacity_source_not_executable` | 账号余量读数（`readings.snapshot` 默认 `include_accounts=True`，含 `workro route` 与 `python -m workro.readings`）未配置容量脚本（未设 `WORKRO_CAPACITY_SCRIPT` 且未显式传入 `capacity_script`）、路径不存在/非普通文件（报 `capacity_source_missing`），或脚本无可执行权限（报 `capacity_source_not_executable`）时直接失败关闭且不启动任何子进程；本机并发饱和度检查（`exec_local.check_local_saturation`）仅读取本机 worker/进程数，不依赖容量脚本 | 环境变量 `WORKRO_CAPACITY_SCRIPT`、调用方显式传入的 `capacity_script`、目标脚本路径与权限 | 为账号余量读数显式设置 `WORKRO_CAPACITY_SCRIPT=/path/to/capacity.sh`（或在调用 `readings.snapshot` 时显式传入 `capacity_script`），确保脚本文件存在且可执行后重试 |
| `shared_git_dir` | `accept` 或 `open-pr` 校验工作树 git 隔离失败（`.git` 是符号链接、共享未验证 git 目录、含 `alternates`、linked worktree 路径/管理文件不匹配或 `tip` 不可达） | `local-exec.json` 的 `repos` 路径、`<state_dir>/worktrees/`、账本 `submit.worktree_path` 与 `receipt.commit` | 去掉路径中的符号链接与异常 `alternates`，确认 `local-exec.json` 指向真实仓路径且不手改 worktree 后重新执行本轮派发 |
| `unknown_submitted` | 派发已过提交点但结果不明（超时、进程异常、回执损坏或远端 `collect` 解析/提交校验失败），节点与槽位被锁定 | `workro status`、`<state_dir>/ledger.jsonl` 末条 `unknown_submitted` 的 `reason`、远端/本机终端状态 | **严禁再次 `dispatch` 同一节点**；先人工核实远端/本机是否已提交，必要时手工收尾后再开新节点或人工处置 |
| `git_push_failed` | `open-pr` 从干净仓向 `repo_push_urls` 推分支失败（远端拒绝、认证失败、凭据助手配置错误或无权限） | `local-exec.json` 的 `repo_push_urls` 与 `push_credential`、命令 stderr 脱敏详情 | 核对 `repo_push_urls` 主机与 `push_credential.host` 一致及助手可执行；若走系统钥匙串见下文第 3 节；`open-pr` 推送失败不会作废已有 `accept`，修好后重跑 `open-pr` |
| 远端 `collect` 退出码 `20` | `needs_human`：代理提问（`CLOUD_ASK.md`）、卡住无新提交或本地改动越界；账本记 `state: "retryable_failed"` / `status: "backpressure"`（非 `unknown_submitted`），返回 `retryable: true` 且仍绑定原终端 | stderr 打印的 `CLOUD_ASK.md`、脱敏 `reason`、远端终端画面与日志 | **只重收，切勿重新 `dispatch`**；人工回复/处理后运行 `workro collect <node>` 或用原 `--run-id`/`--state-dir` 重跑 `bin/workro-run`，在同一终端继续收集 |
| 远端 `collect` 退出码 `24` | `ref_scope_or_snapshot`：缺少派前引用快照或远端引用范围核查失败；账本记 `state: "retryable_failed"` / `status: "backpressure"`（非 `unknown_submitted`），返回 `retryable: true` 且仍绑定原终端 | stderr 脱敏 `reason` 与目标仓/挂载仓远端引用列表 | **只重收，切勿重新 `dispatch`**；核查并恢复异常引用或补齐快照状态后，运行 `workro collect <node>` 或用原 `--run-id`/`--state-dir` 重跑 `bin/workro-run`，在同一终端继续收集 |
| `remote_a_requires_agy` | `remote-a` 仅允许 `agy`（经 `agy-dispatch.sh`）以及已配置合法 `orca` 块的 `codex`/`grok`（经 Orca 受监督 worker CLI）。`claude`、`cursor` 等其余代理保持排除，已记账的旧路由也会在启动前被拒绝 | `workro route` 的 `excluded`、`workro dispatch` 的 `reason` | 重新路由至可用的本机通道，或使用符合任务条件的 `agy-remote` / 已配置 `orca` 块的 `codex-remote`/`grok-remote` |
| `remote_dispatch_quota_low` | 派发脚本在启动前以退出码 `3` 拒绝（额度窗口低于阈值），且远端确认没有任务分支；整条通道暂停选用，直到拒绝信息中写明的最晚重置时间，使用同一配置目录的所有运行都会跳过它 | `workro route` 的 `excluded`、`WORKRO_CONFIG_DIR/quota-holds.json`（通道 ID 对应重置时间的 epoch 秒数） | 改用其他可用通道，或等到重置时间后自动恢复；如需提前解除，删除 `WORKRO_CONFIG_DIR/quota-holds.json` |
| `remote_a_orca_unconfigured` | `remote-a` 上的 `codex`/`grok` 属于**实验性（experimental）**路径（see the follow-up issue linked from PR #38），需要 `WORKRO_CONFIG_DIR/local-exec.json` 中存在合法顶层 `orca` 块、显式设置 `"enabled": true`（必填布尔值，默认 `false`），且对应代理列在 `orca.agents` 中；缺失、未启用或校验失败时路由、体检、派发、回收、回执与释放均失败关闭 | `WORKRO_CONFIG_DIR/local-exec.json` 的 `orca` 块、`workro route` 的 `excluded`、`workro doctor` 的 findings | 若暂不启用实验性 Orca 路径，保持省略或 `"enabled": false` 并改用其他可用通道；若确需试用，在 `local-exec.json` 补齐 `orca` 块并显式设 `"enabled": true`（见第 8.5 节） |
| `orca_submit_unknown` | `remote-a` 的 `orca orchestration worker-start` 超时、被信号中止或返回不确定结果时，当前 attempt 记为终态失败（记录观测到的 `dispatchId`（如有）与 Orca 环境，通过正常终态失败记账释放槽位，**绝不重提同一 attempt**）；但远端可能已有受监督 worker 启动并仍在运行 | `<state_dir>/ledger.jsonl` 中对应 attempt 的 `orca_submit_unknown:env=<environment>` 记录、远端 Orca worker 列表 | 先运行 `orca orchestration worker-list --on <environment> --json` 检查是否残留仍在运行的 worker，必要时用 `orca orchestration worker-show --environment <environment> --dispatch <id> --json` 与 `worker-stop --environment <environment>`/`worker-release --environment <environment>` 清理后，再按常规重试下一 attempt（`bin/workro-run --retry-failed`） |
| `remote_host_changed` | `workro collect <node>`（`remote_dispatch.collect_remote`）发现按当前 `local-exec.json` 解析出的主机绑定（`remote_dispatch._host_binding`，含 `remote_dispatch.host` 与 `remote_dispatch_by_lane.<lane>.host`）与账本 `submit` 记录的绑定不一致（包括有 `host` 派发后改用无 `host` 配置回收，以及无 `host` 派发绑定 `remote_host_none` 后改用有 `host` 配置回收），拒绝执行 `wait`（不写账本） | `WORKRO_CONFIG_DIR/local-exec.json` 的 `remote_dispatch` / `remote_dispatch_by_lane` 与账本 `submit` 事件 `reason` | 将配置恢复为派发时的原 `host` 或原无 `host` 覆盖（见第 8 节）后再运行 `workro collect <node>` |
| `invalid_verdict_schema` | 审查裁决 JSON 不符合严格 5 键模式（仅允许 `repo`、`base`、`tip`、`diff_sha256`、`verdict`，不可多键/少键，且 `repo` 为 `owner/name`、`base`/`tip` 为合法 SHA、`diff_sha256` 为 64 位十六进制） | `<state_dir>/verdicts/...` 对应裁决文件（及 `receipt.report_path`）、`accept` 输出的 `detail` | 修正或重跑审查节点，确保输出精确 5 键且各字段格式与写者 `base`/`tip` 匹配 |
| `local_host_load` | 本机 1 分钟平均负载达到或超过对应上限，或负载读取失败，路由暂缓派出新的本机写者或审查者 | `workro route` 的 `excluded`、`limits.json` 的 `local_host_load_max` | 路由仍可选择其他合规落点。仅剩本机通道时，`bin/workro-run` 在期限内等待并重试。 |
| `local_host_memory` | macOS 报告本机内存压力为严重（`4`），路由暂缓派出新的本机写者或审查者。警告（`2`）不暂缓；数值读不到或非 macOS 系统也不暂缓。仅在设置了 `local_host_load_max` 时检查 | `workro route` 的 `excluded`；在本机运行 `sysctl -n kern.memorystatus_vm_pressure_level` 查看当前值 | 路由仍可选择其他合规落点。仅剩本机通道时，`bin/workro-run` 在期限内等待并重试。 |
| `workro_inflight_cap` | 账本在途派发数已达 `limits.json` 上限：总量 `>= max_inflight_dispatches`（默认四个平面上限之和），或目标 `placement` 在途数 `>= max_inflight_dispatches_by_placement[<placement>]`；`remote` 还限制所有非本机在途派发。`workro dispatch` 零写入拒派（退出码 `1`，`dispatched: false`、`dispatch_outcome: "refused"`、`reason: "workro_inflight_cap"`）；`bin/workro-run` 最长等待到节点 `--timeout`，审查拒绝后、重做写者尚未提交时的派工等待还受剩余审查协调预算约束，预算先到以退出码 `20` 停止并报告 `needs_human`。提交后的审查重做阶段另受持久写者期限约束。若节点期限先到且仍无名额，才以 `rc=1` 退出并在 stderr 打印 `workro-run: dispatch <node> failed (rc=1): workro_inflight_cap` 与 `Next command: ...` | `workro --state-dir <state_dir> status`、`<state_dir>/ledger.jsonl`（未收终态 `receipt` 的 `submit` 及占槽的 `unknown_submitted`/`backpressure`）、`WORKRO_CONFIG_DIR/limits.json`、`bin/workro-run` stderr | 等待现有在途任务完成并写入终态 `receipt`（或排查卡住的 `unknown_submitted` 槽位）；若收到退出码 `20`，按 stderr 的 `Next command` 处理 `needs_human`。若硬件确有余量，按第 6 节同时调高 `limits.json` 的 `max_inflight_dispatches` 与对应 `max_inflight_dispatches_by_placement`（单台 4 核远端主机建议不超过 `5`，继续扩容应分流到另一个 `placement`），再重跑 `Next command` 或按原 `--run-id`/`--state-dir` 续跑 |
| `invalid threshold in limits.json` | `limits.json` 中阈值格式不合法（例如 `max_inflight_dispatches` 非正整数，或 `max_inflight_dispatches_by_placement` 映射/包装对象畸形）时**失败关闭**，`workro dispatch` 零写入拒派（退出码 `1`，不启动写者/远端脚本）；缺失或畸形的 `plane_caps` 也会在 `route` 阶段被拒，错误指出对应的平面键 | `WORKRO_CONFIG_DIR/limits.json`、`bin/workro-run` stderr（`dispatch <node> failed (rc=1): invalid threshold in limits.json`） | 按第 6 节修正 `limits.json`：先检查 `plane_caps.value`，再确保 `max_inflight_dispatches` 为正整数、`max_inflight_dispatches_by_placement` 键为不含空白的非空字符串且值为严格正整数（包装形式仅允许 `value`/`source`/`trial_until`），修好后重试 |
| `cursor_cloud_rate_limit` / `cursor_cloud_retry_cap` | `cursor_cloud` 派发脚本返回退出码 `8`（限流）且 stdout 未产出有效 `agent` 时，记 `before_submit_point`/`backpressure` 回执并释放写前声明（可重试，重试自动改用带 attempt 后缀的分支 `workro/<task>-attempt-<n>`）；单节点累计达到 `3` 次可重试退避后继续派发会以 `cursor_cloud_retry_cap` 零写入拒绝 | `<state_dir>/ledger.jsonl`、`workro dispatch` 输出与 stderr 脱敏尾行 | 稍后重试；触及 `cursor_cloud_retry_cap` 后勿强行重试同一节点，详见第 9 节 |
| `cursor_cloud_network`（退出码 `9`） | `cursor_cloud` 派发脚本返回退出码 `9`（网络异常）时，因请求可能已抵达远端，**不可自动重试**，记入 `unknown_submitted`（`status: "needs_you"`，保留槽位） | `workro status`、`<state_dir>/ledger.jsonl`、远端 Cursor 代理控制台与目标仓远端分支 | **严禁直接重新 `dispatch`**；先人工核实远端是否已创建代理或推送分支后再处置，详见第 9 节 |
| `cursor_stale_head` / `cursor_head_not_descendant` / `cursor_out_of_scope` / `cursor_fetch_failed` | `cursor_cloud.collect_cursor_cloud` 在 `<state_dir>/cursor_scratch/` 临时裸仓预检失败：远端分支仍是派发前旧头或等于基线（`cursor_stale_head`）、拉取失败（`cursor_fetch_failed`）、远端提交不是派发 `base_sha` 的后代（`cursor_head_not_descendant`）、或改动路径越出 `owned_files`/命中禁止的 `.git` 路径（`cursor_out_of_scope`）；均写终态 `failed` 回执 | `<state_dir>/ledger.jsonl`、`workro collect <node>` 输出、远端分支提交历史与 `owned_files` | 核查远端分支相对派发 `base_sha` 的提交与改动范围，修复或另开新节点重新派发（详见第 9 节） |
| `cursor_cloud_collect_timeout`（退出码 `124`） | `cursor_cloud.collect_cursor_cloud` 在 `wait_timeout_s` 内未观测到连续两次 `git ls-remote` 一致的稳定头，写可重收 `backpressure` 回执（`state: "retryable_failed"`、`retryable: true`） | `<state_dir>/ledger.jsonl`、`WORKRO_CONFIG_DIR/local-exec.json` 的 `cursor_cloud.wait_timeout_s`/`poll_s` | **只重收，切勿重新 `dispatch`**；确认远端任务仍在运行或已推送后重跑 `workro collect <node>`（详见第 9 节） |

## 2. 配置自检清单（任务静默落不到非本机通道时逐条核对）

1. **通道未标为 `live`**：`lanes.json` 中目标非本机通道仍为 `entry_present_unprobed`、`stopped` 或 `forbidden`，或 `paused: true`，或缺少非空 `probe` / 合法 `reject_codes`，路由会以 `lane_not_live`/`lane_forbidden`/`lane_paused` 跳过。
2. **任一策略文件仍是 `local_only`**：`repo-policy.json` 或其 `legacy_policy_path`（或 `config.json` 的 `legacy_repo_policy_path`）所指 legacy 文件中，该仓缺项、为 `true`、或 `sha256` 校验不通过，或对应 `stages[].placement_constraint` 为 `local_only`，均会触发出机门锁死本机。
3. **通道 `key` 类型配错**：不经过网关的非本机通道未设为 `"key": "direct"`，或设成 `"gateway"` 却未配置 `config.json`（`gateway_cmd`/`gateway_prefix`）与 `keyallow-map.json`，导致 `key_not_allowed`。
4. **模型名不在当前账户/网关清单中**：路由与网关鉴权 `key_allow`（`keyallow.rated_models_from_config`、`route._key_allowed`）核对的是 `ratings[].model`（目录 ID），走网关通道时未服务该目录型号会返回 `key_not_allowed`；实际传给工作进程 CLI `--model` 的是 `launch_model`（未配置时回退 `model`），若该值不在远端账户 `agy models` 输出里，`agy-dispatch.sh` 会在派前以退出码 `9` 拒绝（详见第 7 节）。
5. **读数映射或账号余量未匹配**：缺少 `readings-map.json` 会使账号 `group` 落为 `"unknown"` 而无法匹配 `routing.json`（触发 `account_reading_missing`），或容量读数过期/耗尽（`capacity_unknown`/`capacity_exhausted`）及 `agent_placement_bans` 也会让非本机候选被跳过。

容量读数不再内置任何默认脚本路径，账号余量读数（`readings.snapshot` / `workro route`）必须通过环境变量 `WORKRO_CAPACITY_SCRIPT` 指定（或在调用 `readings.snapshot` 时显式传入 `capacity_script`）。若未设置该变量或目标路径不存在/不是普通文件，读数会在不调用任何子进程的前提下直接失败关闭并上报 `capacity_source_missing`；若脚本存在但不可执行，则上报 `capacity_source_not_executable`。本机派发前的饱和度检查（`exec_local.check_local_saturation`）仅采集本机 worker 与外部进程数，不读取账号余量，因此未配置容量脚本时仍保持原有本机饱和度判定行为。

> 说明：`stopped`/`forbidden` 通道把 `entry`/`submit_point`/`reject_codes`/`probe` 设为 `null` 已合法，不再影响出机；若 `lanes.json` 存在其他结构不合规（如活通道含 `null`、停用/禁用通道缺键或空串/空列表、非法 `stages` 约束等），`bin/workro-run` 预检会在 `intake` 前直接报 `invalid_lanes_config` 停止，`workro route` 亦直接报 `invalid_lanes_config` 失败关闭，不会静默降级为 `local_only`。

## 3. 系统钥匙串（OS Keychain）下的 `push_credential` 注意事项

`workro open-pr` 与 `bin/workro-run` 在执行 `git push`/`git ls-remote` 时会强制使用隔离临时 `HOME`，且 `accept.py` 明确禁止把 `HOME` 写入 `push_credential.env_passthrough`。在 `gh` 令牌存放在系统钥匙串（OS keychain）的机器上，必须在 `WORKRO_CONFIG_DIR/local-exec.json` 的 `push_credential.helper` 中通过 `env HOME=<path>` 前缀显式传入真实家目录（以下仅占位符路径）：

```json
"push_credential": {
  "host": "github.com",
  "helper": "!env HOME=/path/to/real-home gh auth git-credential"
}
```

说明：该 `helper` 写法已验证可通过 `workro.accept.parse_push_credential` 校验；真实系统钥匙串主机上的 `gh` 端到端推送认证未在 CI 中实测（`未验证`）。

## 4. 脱敏派发脚本（`agy-dispatch.sh`）环境变量与存放位置

仓内脱敏版派发脚本 `vendor/legacy/scripts/cloud/agy-dispatch.sh`（由 `local-exec.json` 的 `remote_dispatch.script` 指向）移除了所有本机路径、主机别名与邮箱字面量，改由环境变量提供并在缺项时失败关闭。

### 4.1 存放位置与加载方式

- **仅存于运维配置目录，严禁入库**：所有真实取值只能保存在本机运维配置目录（`WORKRO_CONFIG_DIR`，默认 `~/.config/workro`）下的独立 `0600` 环境变量清单文件（如 `WORKRO_CONFIG_DIR/dispatch.env`），绝不写入仓库文件或提交历史。
- **由运行 `bin/workro-run` 的 shell 加载**：执行 `bin/workro-run` 前在当前 shell 中加载该 `0600` 清单（`set -a; . "$WORKRO_CONFIG_DIR/dispatch.env"; set +a`）。`bin/workro-run` 会继承该环境给 `workro dispatch` / `workro collect`，再经 `exec_local._scrubbed_worker_env()` 剔除凭据类变量后保留 `WORKRO_*` 配置并传入 `agy-dispatch.sh`。

### 4.2 本机侧（发起端）必填环境变量

| 变量名 | 作用 | 未设行为 | 占位示例 |
|---|---|---|---|
| `WORKRO_VENDOR_ROOT` | 本机/默认 `vendor/legacy` 根目录路径；`--host` 转发在未设 `WORKRO_REMOTE_VENDOR_ROOT` 时回退使用 | 与 `WORKRO_REMOTE_VENDOR_ROOT` 均未设时，`--host` 转发在执行 `ssh` 前失败关闭 | `/path/to/workro/vendor/legacy` |
| `WORKRO_REPO_POLICY` | 本机出机门（`egress-gate.sh` / `policy.sh`）读取的仓库策略 JSON 文件路径 | 派发前出机门报 `policy_unavailable` 并以退出码 `66` 失败关闭 | `/path/to/workro-config/legacy-repo-policy.json` |
| `WORKRO_CLOUD_LANE_FILE` | 本机出机门读取的允许上云仓库清单文件路径 | 派发前出机门报 `lane_unavailable` 并以退出码 `66` 失败关闭 | `/path/to/workro-config/cloud-lane.md` |

### 4.3 远端侧（使用 `--host` 时生效 / 白名单转发）

`agy-dispatch.sh` 在 `--host` 转发（`host_forward`）时只按显式白名单将 `WORKRO_REMOTE_*` 映射为远端同名 `WORKRO_*` 变量并单引号转义传入 `ssh` 命令，不透传本机 `WORKRO_REPO_POLICY` 或无关/凭据环境变量：

| 变量名 | 转发目标 / 作用 | 是否必填与未设行为 | 占位示例 |
|---|---|---|---|
| `WORKRO_REMOTE_HOST` | 远端 SSH 主机别名（`--host` 未显式传参或传空时回退读取；通过 `bin/workro-run` 派发时 `remote_dispatch` 会显式传入 `local-exec.json` 的 `remote_dispatch.host`） | `--host` 未带主机名且本变量未设时失败关闭 | `host-x` |
| `WORKRO_REMOTE_VENDOR_ROOT` | 远端机器上的 `vendor/legacy` 根目录路径（用于定位远端 `${remote_vendor_root}/scripts/cloud/agy-dispatch.sh`，优先于 `WORKRO_VENDOR_ROOT`） | 远端目录布局与本机不同时必填；与 `WORKRO_VENDOR_ROOT` 均未设时失败关闭 | `/path/to/remote-workro/vendor/legacy` |
| `WORKRO_REMOTE_REPO_POLICY` | `--host` 转发时映射为远端 `WORKRO_REPO_POLICY`（远端仓库策略 JSON 文件路径） | 未设时不转发；远端未另配时远端出机门失败关闭 | `/path/to/remote-config/legacy-repo-policy.json` |
| `WORKRO_REMOTE_CLOUD_LANE_FILE` | `--host` 转发时映射为远端 `WORKRO_CLOUD_LANE_FILE`（远端允许上云仓库清单文件路径） | 未设时不转发；远端未另配时远端出机门失败关闭 | `/path/to/remote-config/cloud-lane.md` |
| `WORKRO_REMOTE_POLICY_REQUIRED` | `--host` 转发时映射为远端 `WORKRO_POLICY_REQUIRED`（空格分隔的策略文件必含条目键，防止策略文件被清空或漏条目） | **可选**；未设时不转发 | `owner/repo-a owner/repo-b` |

> 说明：远端使用 `--where cloud` 时，`host_forward` 白名单另支持 `WORKRO_REMOTE_ATTACHED_REPOS`（映射为远端 `WORKRO_ATTACHED_REPOS`，无附加仓时可显式设为空串 `""`）及可选的 `WORKRO_REMOTE_SSH_REMOTE_PREFIX`（映射为远端 `WORKRO_SSH_REMOTE_PREFIX`）。

### 4.4 `0600` 环境变量清单占位模板与加载示例

以下路径、主机名与邮箱标识均为占位符；切勿将真实值写入仓库：

```sh
# 仅存放在运维配置目录，权限固定为 0600（如 /path/to/workro-config/dispatch.env）
# chmod 600 /path/to/workro-config/dispatch.env

# 本机侧（发起端）
WORKRO_VENDOR_ROOT="/path/to/workro/vendor/legacy"
WORKRO_REPO_POLICY="/path/to/workro-config/legacy-repo-policy.json"
WORKRO_CLOUD_LANE_FILE="/path/to/workro-config/cloud-lane.md"

# 远端侧（--host 转发时使用）
WORKRO_REMOTE_HOST="host-x"
WORKRO_REMOTE_VENDOR_ROOT="/path/to/remote-workro/vendor/legacy"
WORKRO_REMOTE_REPO_POLICY="/path/to/remote-config/legacy-repo-policy.json"
WORKRO_REMOTE_CLOUD_LANE_FILE="/path/to/remote-config/cloud-lane.md"
# 可选：策略文件必含条目键（空格分隔）
# WORKRO_REMOTE_POLICY_REQUIRED="owner/repo-a owner/repo-b"
```

运行 `bin/workro-run` 前在当前 shell 加载该 `0600` 清单：

```sh
export WORKRO_CONFIG_DIR="/path/to/workro-config"
set -a
. "${WORKRO_CONFIG_DIR}/dispatch.env"
set +a

bin/workro-run \
  --task-file /path/to/task.md \
  --repo owner/name \
  --allowed-file docs/example.md \
  --data-level normal \
  --title "docs: 示例变更"
```

## 5. 批量任务规格（`--task-spec`）与单任务 `data_level`

`bin/workro-run` 支持通过可重复的 `--task-spec <JSON>` 并行推进多个独立任务（不可与 `--task-file`/`--allowed-file`/`--title`/`--verify` 混用）。每个 `--task-spec` JSON 支持以下键：

| 键 | 必填 | 说明 |
|---|---|---|
| `task_file` | 是 | 任务说明文件路径（相对该规格 JSON 所在目录） |
| `allowed_files` | 是 | 非空字符串列表，该任务允许改动的文件清单 |
| `title` | 是 | 非空 PR 标题 |
| `verify` | 否 | 非空字符串列表，该任务的验收命令（省略时沿用 `accept-policy.json`） |
| `data_level` | 否 | 单任务数据级别，合法取值仅限 `"normal"`、`"local_only"`、`"phi"`。提供时覆盖该任务的 `implement` 与 `review` 交接（及该任务失败续跑命令中的 `--data-level`）；省略时回退到命令行 `--data-level`。若任一 `--task-spec` 携带非法 `data_level`（含 `null`、空串、非字符串或其他未知值），`bin/workro-run` 会在任何派发之前整批拒绝退出。 |

占位示例（同一批次以 `--data-level normal` 启动，同时将敏感任务锁定在 `local_only` 本机执行，其余省略 `data_level` 的任务继续按 `normal` 路由）：

```json
{
  "task_file": "task-local.md",
  "allowed_files": ["docs/local-note.md"],
  "verify": ["python3 -I -B -m unittest"],
  "title": "docs: 仅本机执行的示例任务",
  "data_level": "local_only"
}
```

## 6. 在途派发并发上限（`limits.json`）

路由时可用 `local_host_load_max` 限制本机负载。其 `value` 对象须同时提供 `writer` 和 `review` 两个有限正数，分别用于写者和审查者。省略此键或执行静态预检时，路由跳过负载采样。磁盘不足时优先报告 `local_disk_low`。

`workro dispatch` 在派发写者/审查者前（并在持有账本排他锁写 `submit` 前二次复核），从 `WORKRO_CONFIG_DIR/limits.json` 读取在途派发上限（以 `src/workro/dispatch.py` 为准）：

| 键 | 必填 / 默认 | 作用与校验规则 |
|---|---|---|
| `plane_caps` | 必填 | 仅接受 `{"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}}`；四个平面须齐全且值为严格正整数，`local` 须等于 `local_workers` 硬上限。可选 `source`、`trial_until` 元数据。 |
| `max_inflight_dispatches` | 可选（默认四个平面上限之和） | **全局总量上限**（所有 `placement` 合计）。须为严格正整数（`> 0`，拒绝 `0`/负数/布尔/浮点/字符串）；支持直接写整数或包装形式 `{"value": <正整数>, "source": "..."}`。 |
| `max_inflight_dispatches_by_placement` | 可选（默认不设分位点上限） | **按 `placement` 的分位点上限映射**（例如 `{"local": 3, "agy_cloud": 5}`），**在全局总量 `max_inflight_dispatches` 之外叠加生效**。键须为不含空白的非空 `placement` 名，值须为严格正整数；空对象 `{}` 合法且等同不设分位点上限。支持直接写对象或包装形式 `{"value": {...}, "source": "..."}`（包装对象仅允许 `value`、`source`、`trial_until` 键，其中 `value` 须为映射对象，可选 `source`/`trial_until` 须为非空无首尾空白字符串，不得混入其他键）。 |

### 6.1 校验、计数与失败关闭规则

- **总量与分位点同时生效**：派发将 `plane_caps.value` 合入分位点上限，同名键取较小值；`remote` 同时限制全部非本机在途派发。全局总量上限与分位点上限叠加。批处理有 `plane_caps` 时以四个平面上限之和限制并发；旧配置仅在计算批处理池大小且未配置 `plane_caps` 时回退到 `local_workers` 硬上限。
- **平面配置失败关闭**：加载配置、路由及派发均拒绝缺失或畸形的 `plane_caps`，错误会指出缺失或无效的平面键。
- **占槽与释槽边界**：从写入 `submit`（`status: "submitted"`）起占槽，直到收到绑定的终态 `receipt` 才释放。调度 `claim`、租约 `release`、可重收 `backpressure`/`before_submit_point` 回执（如远端 `collect` 退出码 `20`/`24`）以及 `unknown_submitted` **都不会**释放槽位。`local` 会统计所有路由到 `placement: "local"` 的本机通道（包括自定义本机 lane ID）。
- **畸形配置失败关闭（fail closed）**：若 `max_inflight_dispatches` 非正整数，或 `max_inflight_dispatches_by_placement` 不是映射对象、含空键/空白键、含 `0`/负数/布尔/浮点/字符串/嵌套对象值，或包装对象缺 `value`/带非法键/非字符串元数据，`workro dispatch` 会直接拒派（退出码 `1`，`reason: "invalid threshold in limits.json"`），不写任何账本事件、不启动写者或远端脚本。

### 6.2 `limits.json` 配置示例（包装形式与扁平形式）

包装形式（推荐，与仓库 `config/limits.json` 风格一致，使用 `{"value": ..., "source": ...}`）：

```json
{
  "freshness_s": { "value": 600, "source": "default-unsourced" },
  "local_workers": { "value": [2, 3], "source": "default-unsourced" },
  "plane_caps": { "value": { "cloud": 3, "remote": 5, "vm": 3, "local": 3 } },
  "external_procs": { "value": 12, "source": "ops" },
  "max_inflight_dispatches": { "value": 8, "source": "ops" },
  "max_inflight_dispatches_by_placement": {
    "value": {
      "local": 3,
      "agy_cloud": 5
    },
    "source": "ops"
  }
}
```

仅可选的派发上限支持扁平形式（`plane_caps` 仍须保持包装形式）：

```json
{
  "max_inflight_dispatches": 8,
  "max_inflight_dispatches_by_placement": {
    "local": 3,
    "agy_cloud": 5
  }
}
```

### 6.3 拒派在 `bin/workro-run` 输出中的表现

触及总量或分位点上限时，`workro dispatch` 返回退出码 `1` 并向 stdout 输出 JSON（如 `{"dispatched": false, "dispatch_outcome": "refused", "reason": "workro_inflight_cap"}`），账本零写入。`bin/workro-run` 通常等待并重试到该节点 `--timeout`（默认 1800 秒）；审查拒绝后、重做写者尚未提交时的派工等待还受剩余审查协调预算约束，预算先到会以退出码 `20` 停止并报告 `needs_human`。提交后的审查重做阶段另受持久写者期限约束。只有节点期限先到且仍无名额，才以退出码 `1` 失败并在 **stderr** 输出：

```text
workro-run: dispatch <node> failed (rc=1): workro_inflight_cap
Next command: WORKRO_CONFIG_DIR=/path/to/workro-config workro --state-dir /path/to/workro-state dispatch <node> --spec-file /path/to/workro-state/runs/<run_id>/<node>-spec.md
```

- 使用 `--task-spec` 批量模式时，被拒任务的子工作线程还会在 stderr 补打 `[<run_id>-<index>] <spec_file>: 1` 与 `[<run_id>-<index>] Next command: ...`。
- 若因 `limits.json` 映射畸形失败关闭，则不等待，上述输出中的 `workro_inflight_cap` 会替换为 `invalid threshold in limits.json`。
- 处置方式：等现有在途任务完成（或排查 `workro status` 中的 `unknown_submitted`），必要时在确认主机余量后调整 `limits.json`，再执行 `Next command` 或沿原 `--run-id`/`--state-dir` 续跑 `bin/workro-run`；若以退出码 `20` 停止，按 stderr 的 `Next command` 处理 `needs_human`。

### 6.4 远端并发容量参考

实测参考：一台 4 核远端主机承载 5 个并发写者时，最初几分钟的负载峰值接近核心数的 2.7 倍（约 2.7x）。因此单台 4 核远端主机建议以 `5` 作为 `max_inflight_dispatches_by_placement` 的上限参考；如需继续扩大并发规模，应将新增写者分流到另一个 `placement`（独立主机/位点并在映射中为其单独配额），不要继续提高同一台 4 核主机的上限。

## 7. 评级 `model` / `launch_model` 与目录预检

`WORKRO_CONFIG_DIR/routing.json` 中每条 `ratings[]`（结构定义见 `schema.RATING`）区分目录型号 `model`（必填）与启动参数 `launch_model`（可选），用于在不污染公开目录 ID、网关鉴权与能力评级的前提下，向底层工作进程 CLI 传递特定后缀型号或网关分组名。下文示例均使用通用占位名（`example-model`、`example-model-high`、`group/example`）。

### 7.1 `model` 与 `launch_model` 的语义分工

| 字段 | 是否必填 | 作用范围 | 说明 |
|---|---|---|---|
| `model` | 必填 | 目录预检、网关 `key_allow`、能力评级与家族校验 | 必须登记在仓内 `catalog/model-info.json` 中的规范目录 ID（如 `example-model`）。`policy.validate_routing_catalog`、`keyallow.rated_models_from_config`、`route._key_allowed`、`route.route` 与 `dispatch._load_allowed_models_by_agent` 均以 `model` 作为逻辑模型标识。 |
| `launch_model` | 可选 | 工作进程 CLI `--model` 参数及账本绑定 | 派发时实际传给工作进程 CLI `--model` 的值；省略时回退为 `model`。本机 Orca 派单（`exec_local._execute_local_orca_worker`）、本机非仓执行（`exec_local._execute_local_non_repo`）与远端派发（`remote_dispatch.execute_remote`）均使用 `dispatch.launch_model or dispatch.model`；`route._build_item`、账本 `route`/`submit`/`receipt` 事件与 `cli._review_plan_from_route_result` 均会原样保留该字段。 |

通用配置占位示例：

```json
{
  "id": "impl-example-suffix",
  "source": "catalog/model-info.json#example-model/high",
  "task_type": "implement",
  "agent": "codex",
  "family": "openai",
  "group": "openai",
  "model": "example-model",
  "launch_model": "example-model-high",
  "effort": "high",
  "priority": 0
}
```

```json
{
  "id": "rev-example-group",
  "source": "catalog/model-info.json#example-model/high",
  "task_type": "review",
  "agent": "codex",
  "family": "openai",
  "group": "openai",
  "model": "example-model",
  "launch_model": "group/example",
  "effort": "high",
  "priority": 0
}
```

### 7.2 允许的两种 `launch_model` 形态（`types.valid_launch_model`）

`workro.types.valid_launch_model` 要求 `value` 与 `model` 均为非空 `str`，且仅接受以下两种形态（全部字符仅限小写字母、数字及规定分隔符，不接受大写字母、空白字符或换行）：

1. **分组形式 `group/<id>`**：以 `group/` 开头，`<id>` 为 1–64 字符的小写字母、数字或连字符，且首尾必须为 `[a-z0-9]`（匹配 `group/[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?`），例如 `group/example`。
2. **同族后缀形式 `<model>-<suffix>`**（亦允许直接等于 `<model>`）：整串长度 2–64 字符且匹配 `[a-z0-9][a-z0-9.-]{1,63}`；要么 `launch_model == model`（如 `example-model`），要么以 `<model>-` 开头且后缀 `<suffix>` 为非空、以 `.` 或 `-` 分隔的字母数字段（匹配 `[a-z0-9]+(?:[.-][a-z0-9]+)*`，不含连续或首尾 `.`/`-`），例如 `example-model-high`。

### 7.3 拒绝的值与全链路拦截边界

以下 `launch_model` 值一律拒绝：

- **任意 `fast` 变体**：凡包含 `fast` 子串的值（如 `example-model-fast`、`group/fast-example`），在 `types.valid_launch_model` 与 `route._normalize_model` 中均被拒绝。
- **保留名与禁用表项**：保留词 `auto`、`fast`、`default`、`inherit`（`types.valid_launch_model`、`route.BANNED_MODEL_EFFORT`、`exec_local.FORBIDDEN_MODELS`），以及 `routing.json` 中 `disabled_models` 列出的名称（大小写不敏感，经 `route._disabled_model_set` 与 `route._normalize_model` 核对）。
- **非法形态或未绑定 `model`**：非字符串/`null`/空串、无关模型名、无连字符粘连（如 `example-modelx`）、非 `group/` 前缀、大写字母（如 `group/EXAMPLE`）、首尾空白或换行、空后缀或重复/尾随分隔符（如 `example-model-`、`example-model--high`、`example-model-..`、`group/-`、`group/example-`）、超过 64 字符长度限制。
- **派发一致性与参数安全违规**：远端派发在参数含 NUL 或疑似密钥形态时拒绝（`secret_in_argv`）；派发期若 `routing.json` 对应评级的 `launch_model` 与已记账 `route` 事件不符或存在同条件多条评级歧义，拒绝并报 `route_launch_model_mismatch`；`submit` 与 `write_ahead` 绑定不符报 `submit_claim_mismatch`。

全链路 6 处拦截边界与对应函数：

| 边界阶段 | 校验函数 | 拒绝表现 |
|---|---|---|
| 配置加载（load） | `route.load_config` -> `route._invalid_launch_models`（结合 `types.valid_launch_model`、`route._disabled_model_set`、`route._normalize_model`） | 返回 `{"reason": "invalid_launch_model (<rating_id>, ...)"}` |
| 启动只读预检（preflight） | `route.preflight_lanes_config` -> `route._invalid_launch_models` | 在 `intake` 前失败关闭，返回 `invalid_launch_model (<rating_id>, ...)`，零账本与配置写入 |
| 路由（route） | `route.route` -> `route._invalid_launch_models` | 返回 `blocked("invalid_launch_model", ...)` 并在 `excluded` 列出违规评级 ID |
| 派发入口与本机派发（dispatch） | `dispatch._consume_route`（调用 `types.valid_launch_model`）、`dispatch._load_allowed_models_by_agent`（调用 `route._invalid_launch_models` 并核对 `route` 与 `routing.json` 一致性）、`exec_local.validate_dispatch` -> `exec_local._validate_launch_model`、`dispatch.find_bound_submit_and_receipt` | 零写入拒派，报 `invalid_launch_model`、`route_launch_model_mismatch` 或 `submit_claim_mismatch`（不静默丢弃非法 `launch_model`） |
| 账本校验（ledger） | `ledger.validate_event` -> `types.valid_launch_model` | 任意含 `launch_model` 的事件（`route`/`submit`/`receipt` 等）若缺有效 `model` 或形态非法，抛 `LedgerError("invalid launch_model for model")` |
| 远端派发（remote dispatch） | `remote_dispatch.execute_remote` -> `types.valid_launch_model` 与 `exec_local._validate_launch_model`（及参数密钥检查） | 零写入返回 `status="rejected"`，原因码 `invalid_launch_model` 或 `secret_in_argv` |

### 7.4 目录与通道启动只读预检（`policy.validate_routing_catalog` / `route.preflight_lanes_config`）

启动预检按只读方式校验 `lanes.json`、`routing.json`、仓内目录 `catalog/model-info.json`（`policy.load_catalog_models` 以无跟随符号链接方式读取常规 JSON 文件）与可选目标仓策略（`policy.load_repo_policy` + `route.parse_repo_policy`）。命中以下任一拒绝码均在 `intake` 前失败关闭，不修改配置、策略或账本：

| 预检拒绝码 | 校验函数与触发条件 | 运维处置步骤 |
|---|---|---|
| `rated_model_not_in_catalog` | `policy.validate_routing_catalog`（由 `route.preflight_lanes_config` 调用）：`routing.json` 中有 `ratings[].model` 未登记在 `catalog/model-info.json`（返回 `rated_model_not_in_catalog (<label>:<model>, ...)`），或目录文件缺失/为符号链接/非正规文件/JSON 损坏或为空（返回 `rated_model_not_in_catalog: catalog unavailable`）。校验对象是目录 ID `model`，而非 `launch_model`。 | 1. 确认仓内 `catalog/model-info.json` 为可读常规文件且格式完整。<br>2. 将 `WORKRO_CONFIG_DIR/routing.json` 中违规的 `ratings[].model` 改为已登记的目录型号；若底层 CLI 需要带后缀或分组名，将目录型号留在 `model`，把 CLI 参数改填到 `launch_model`。<br>3. 若确为新发布模型，先按 [model-info.md](model-info.md) 流程补充公开目录与文档后再重跑。 |
| `rated_lane_not_live` | `route.preflight_lanes_config`：`routing.json` 中某条 `ratings[]` 的 `agent` 在 `lanes.json` 里没有任何 `status: "live"` 的匹配通道（包括对应通道处于 `entry_present_unprobed`/`stopped`/`forbidden`，或根本没有配置该 `agent` 的通道）。 | 1. 经探针确认目标通道可用后，在 `WORKRO_CONFIG_DIR/lanes.json` 将对应通道 `status` 改为 `"live"`，并保证 `entry`/`submit_point`/`probe` 非空且 `reject_codes` 有效不含 `0`。<br>2. 若该 `agent` 暂不投入运行，则从 `WORKRO_CONFIG_DIR/routing.json` 移除对应 `ratings` 条目。 |
| `repo_local_only_no_local_lane` | `route.preflight_lanes_config(config_dir, repo=...)`：传入 `repo` 时，经 `policy.load_repo_policy` 与 `route.parse_repo_policy` 合并判定该仓不允许出机（包括 `repo-policy.json` 缺失/校验失败、`local_only: true` 或 legacy 策略未同时显式放行），且所有被 `ratings` 匹配到的 `live` 通道中没有任何 `placement: "local"` 的通道（未评级的本机 `live` 通道与非 `live` 的本机通道均不计入）。注：`bin/workro-run` 的 `preflight` 当前调用 `route.preflight_lanes_config(cfg_dir)` 未传 `repo`，传入 `repo` 调用预检时触发本校验。 | 1. 若该仓必须锁定本机：在 `WORKRO_CONFIG_DIR/lanes.json` 启用至少一条 `placement: "local"`、`status: "live"` 的通道，并在 `WORKRO_CONFIG_DIR/routing.json` 为该通道对应的 `agent` 添加评级。<br>2. 若该仓允许非本机出机：在 `WORKRO_CONFIG_DIR/repo-policy.json` 与其 `legacy_policy_path`（或 `config.json` 的 `legacy_repo_policy_path`）所指 legacy 文件中同时显式写入 `"local_only": false`（且 `repo_class` 为 `"normal"` 或省略），并重算 `repo-policy.json` 的 `sha256`。 |

### 7.5 兜底评级 `ratings[].last_resort`

`ratings[]` 可选布尔字段 `last_resort`（非布尔值如字符串 `"true"`、`1`、`null` 使 `route` 返回 `invalid_routing_config`；`false` 与省略等价）。`route` 先在去掉所有 `last_resort: true` 评级的配置上求出基准结果 R0；除高风险（`risk: "high"`）评审节点外一律原样返回 R0，因此兜底评级永不作为写手、也不参与普通评审或高风险 `security` 评审。

高风险盲评在两条路径下可触发兜底重试，其余所有节点与 R0 原因一律原样返回 R0（含 `excluded`）：

1. **双席配对路由**（无存活兄弟盲评席位，`required_reviewer_families == 2`）：仅当 R0 为 `two_reviewer_families_unavailable` 时重试；兜底候选排在全部普通候选之后，且只能填第二评审席位，两席仍须为不同的非写手家族且不共用账户；重试成功则返回该配对（`excluded` 与 R0 相同），否则原样返回 R0。
2. **单席补位路由**（兄弟盲评席位已存活，`required_reviewer_families == 1`，`live_sibling == True`）：仅当存活兄弟席位自身未使用兜底评级且 R0 为 `no_legal_candidate` 时重试；兜底候选须满足与普通候选相同的写手家族、兄弟家族、兄弟账户与账户容量规则。重试成功时决策带 `"last_resort": true`（`excluded` 与 R0 相同），且 `workro route` 写入的 `route` 事件在 `review_plan` JSON 中记录 `"last_resort": true`，保证同一次评审的两席盲评（包括裁决重试与预提交重路由）在任何路径上至多只有一席由兜底评级承担；重试失败则原样返回 R0。

重试配对中各席位的 `single_legal_candidate` 只统计对该席位合法的候选：兜底候选永不计入第一席位；第二席位统计所有可填入该席位的候选（含兜底候选）。没有任何兜底评级时，该标志与 R0 完全一致。

## 8. 原生 Agy 云端通道（`agy_cloud` 与 `remote_dispatch_by_lane`）

原生 Agy 云端通道允许当前宿主机直接调用 `agy-dispatch.sh --where cloud`（不经 SSH `--host` 转发到远端机）派发与回收任务，同时保留其他非本机通道继续沿用顶层 `remote_dispatch`（带 `host`）的既有行为。下文行为以 `src/workro/remote_dispatch.py` 与 `src/workro/route.py` 为准；示例均为通用占位符（`example-lane`、`/path/to/agy-dispatch.sh`、`id:<project-id>::<path>`、`host-x`）。

### 8.1 `local-exec.json` 的 `remote_dispatch_by_lane`（`remote_dispatch.load_remote_config`）

`WORKRO_CONFIG_DIR/local-exec.json` 支持可选顶层对象 `remote_dispatch_by_lane`，以 `lanes.json` 中的通道 `id` 为键，按通道覆盖 `remote_dispatch`（或其顶层扁平别名 `remote_dispatch_script`/`remote_host`/`remote_worktree`/`remote_where`/`remote_base`/`remote_wait_timeout_s`/`remote_stall_timeout_s`）的字段：

| 覆盖键 | 在覆盖对象中是否必填 | 未声明时是否继承 `remote_dispatch` | 校验规则与拒绝码 |
|---|---|---|---|
| `script` | 否（但覆盖或默认至少一侧须提供） | 继承 | 经 `remote_adapter.validate_entry_path` 校验（绝对路径、不含 `..`、非 shell/解释器启动器、不含密钥形态；执行前要求常规可执行文件），否则报 `missing_remote_dispatch_script` / `invalid_remote_dispatch_script` / `remote_dispatch_script_not_executable` |
| `where` | 否（但覆盖或默认至少一侧须提供） | 继承 | 仅限 `"cloud"` 或 `"local"`（`VALID_WHERES`），否则报 `missing_remote_where` / `invalid_remote_where` |
| `worktree` | 否（但覆盖或默认至少一侧须提供） | 继承 | 合法非空标识符（无空白、无 `..`、不以 `-` 开头、不含密钥形态），否则报 `missing_remote_worktree` / `invalid_remote_worktree` |
| `base` | 否 | 继承 | 可选基线分支/提交标识；畸形报 `invalid_remote_base`。在 `agy_cloud` 与 `remote-a` 通道派发给 `agy-dispatch.sh` 时，非返工的可变分支名会被固定为引擎记录的不可变 40 位 `dispatch.base_sha`（缺失报 `missing_base_sha`，显式冲突 SHA 报 `base_mismatch`） |
| `wait_timeout_s` | 否（默认 `5400.0`） | 继承 | 数值且 `0 < v <= 86400.0`（拒绝布尔值）；畸形报 `invalid_wait_timeout_s` |
| `stall_timeout_s` | 否（未配置时由 `remote_dispatch.stall_timeout_s` 回退为 `DEFAULT_STALL_TIMEOUT_S = 900.0`） | 继承 | 与 `wait_timeout_s` 相同：数值且 `0 < v <= 86400.0`（拒绝布尔值）；畸形报 `invalid_stall_timeout_s` |
| `host` | **可选** | **不继承** | `remote_dispatch.load_remote_config` 对命中 `remote_dispatch_by_lane.<lane>` 的通道只读取覆盖对象自身的 `host`：省略或为 `null` 时解析为无 `host`（`None`），**不会**回退继承顶层 `remote_dispatch.host`；显式给定非空串时经 `remote_adapter.validate_handle` 校验，空串 `""` 或非法句柄报 `invalid_remote_host`。未列入 `remote_dispatch_by_lane` 的其他通道仍按顶层 `remote_dispatch` 加载，且 `host` 仍为必填（缺省报 `missing_remote_host`） |

失败关闭规则：

- `remote_dispatch.load_remote_config` 在每次加载时都会**预先校验 `remote_dispatch_by_lane` 的全部条目**（不仅限于当前 `lane`）：若 `remote_dispatch_by_lane` 非 JSON 对象、任一通道键非法或含密钥形态、条目非对象、包含上述 7 键与 `worktree_by_repo` 之外的未知键、或任一字段值畸形，均直接失败关闭（`invalid_exec_config` 或对应 `missing_*`/`invalid_*`），绝不静默回退到顶层 `remote_dispatch` 默认主机。

通用配置占位示例（`example-lane` 走宿主机原生无 `host` 云端派发；未覆盖的 `example-vm-lane` 继续沿用顶层 `remote_dispatch` 的 `host-x`）：

```json
{
  "repos": { "owner/name": "/path/to/repo" },
  "repo_selectors": { "owner/name": "id:<project-id>" },
  "repo_push_urls": { "owner/name": "https://github.com/owner/name.git" },
  "remote_dispatch": {
    "script": "/path/to/agy-dispatch.sh",
    "host": "host-x",
    "worktree": "id:<project-id>::<path>",
    "where": "local",
    "wait_timeout_s": 5400
  },
  "remote_dispatch_by_lane": {
    "example-lane": {
      "script": "/path/to/agy-dispatch.sh",
      "where": "cloud",
      "worktree": "id:<project-id>::<path>",
      "base": "main",
      "wait_timeout_s": 1800
    }
  }
}
```

按目标仓选择远端 worktree（`worktree_by_repo`）：

`remote_dispatch.load_remote_config` 按派发目标仓（`repo`，`owner/name` 形式）选取远端 `worktree`，优先级从高到低为：

1. `remote_dispatch_by_lane.<lane>.worktree_by_repo["owner/name"]`（仅当前 `lane` 的条目生效）；
2. `remote_dispatch.worktree_by_repo["owner/name"]`（或其顶层别名 `remote_worktree_by_repo`；两者同时设置时必须完全相等，否则报 `invalid_remote_worktree`）；
3. 单一 `worktree`（即 `remote_dispatch_by_lane.<lane>.worktree`，未覆盖时继承 `remote_dispatch.worktree` / `remote_worktree`）。

- 键必须是合法的 `owner/name` 仓库键（否则报 `invalid_exec_config`）；值沿用上文与 8.4 已说明的绝对路径选择器形式（绝对路径、`path:<绝对路径>` 或 `id:<project-id>::<绝对路径>`），畸形值或映射本身非 JSON 对象报 `invalid_remote_worktree`。
- `worktree_by_repo` 是 `remote_dispatch_by_lane.<lane>` 中除上表 7 键（`script`/`where`/`worktree`/`base`/`wait_timeout_s`/`stall_timeout_s`/`host`）之外唯一允许的额外键；与其他字段一样，每次加载都会预先校验所有通道的 `worktree_by_repo`（不仅限于当前 `lane`）。
- 未在任何映射中列出的目标仓回退到单一 `worktree`；该值仍须遵守 8.4 的专用 Orca worktree 约束。

占位示例（`example-org/demo` 在 `example-lane` 上使用通道级映射，`example-org/tools` 使用全局映射，其他仓回退到单一 `worktree`）：

```json
{
  "remote_dispatch": {
    "script": "/path/to/agy-dispatch.sh",
    "host": "host-x",
    "where": "local",
    "worktree": "id:<project-id>::/path/to/default-worktree",
    "worktree_by_repo": {
      "example-org/demo": "path:/path/to/demo-worktree",
      "example-org/tools": "id:<project-id>::/path/to/tools-worktree"
    }
  },
  "remote_dispatch_by_lane": {
    "example-lane": {
      "where": "cloud",
      "worktree_by_repo": {
        "example-org/demo": "id:<project-id>::/path/to/demo-cloud-worktree"
      }
    }
  }
}
```

### 8.2 无 `host` 派发 / 回收与双向主机绑定校验（`remote_dispatch._host_binding`、`remote_dispatch.execute_remote`、`remote_dispatch.collect_remote`）

- **省略 `--host`**：当 `remote_dispatch.load_remote_config` 解析出 `cfg["host"] is None` 时：
  - `remote_dispatch.execute_remote` 调用 `agy-dispatch.sh` 时**不传 `--host`**（直接以 `--where`、`--worktree`、`--repo`、`--task`、`--prompt-file`、`--model`、`--base`、`--purpose` 启动）。
  - `remote_dispatch.collect_remote` 调用 `agy-dispatch.sh wait` 时同样**不传 `--host`**（以 `wait --terminal <handle> --task <task> --timeout <N>` 执行）。
- **主机绑定标签（`remote_dispatch._host_binding`）**：
  - `host is None` 时返回常量 `HOST_BINDING_NONE`（`"remote_host_none"`）；`host` 非空时返回 `"remote_host_sha256:<sha256(host)>"`。
  - `remote_dispatch.execute_remote` 将该绑定串写入账本 `submit` 事件的 `reason` 字段；当 `attempt_id > 1` 时追加 `:attempt_task` 后缀（例如 `remote_host_none:attempt_task`），表示 `--task` 使用了 `remote_dispatch._cloud_task` 生成的带 attempt 任务名。
- **回收阶段双向拒绝（`remote_dispatch.collect_remote`）**：
  - `collect_remote` 按 `execution.lane` 重新调用 `load_remote_config`，去掉 `submit.reason` 中可选的 `:attempt_task` 后缀，并与当前配置对应的 `_host_binding(cfg["host"])` 精确比对：
    1. **有 `host` 派发 → 无 `host` 回收**：提交记录绑定了 `remote_host_sha256:<hex>`，若回收时当前通道改配为无 `host`（解析为 `remote_host_none`），直接拒绝并报 `remote_host_changed`。
    2. **无 `host` 派发 → 有 `host` 回收**：提交记录绑定了 `remote_host_none`，若回收时删掉了 `remote_dispatch_by_lane.<lane>`（导致回退到顶层 `remote_dispatch.host`）或在覆盖项中新增了 `host`，同样直接拒绝并报 `remote_host_changed`。
  - 两种拒收均**不执行 `wait`、不写账本**；将 `local-exec.json` 恢复为派发时的原配置后重跑 `workro collect <node>` 即可继续回收。

### 8.3 `lanes.json` 中的 `agy_cloud` 通道与 `priority` 优先级（`route.route`、`route._priority`）

- 在 `WORKRO_CONFIG_DIR/lanes.json` 中为原生 Agy 云端声明一条 `status: "live"` 且 `"placement": "agy_cloud"` 的通道（结合 `route.BASE_AGENT_ALLOWED_PLACEMENTS`，`agy` 与 `claude` 均允许路由到 `agy_cloud`）。
- `route.route` 对全部合法候选 `(rating, lane, account)` 按元组排序：`(_work_kind_rank, _priority(rating), _priority(lane), paid, -remaining, account, lane_id, rating_id)`，其中 `route._priority` 缺省值为 `999`，**数值越小优先级越高**。
- 因此，在相同 `work_kind` 匹配度与同级 `rating.priority` 下，给 `placement: "agy_cloud"` 的通道配置**更小的 `priority` 数值**（例如 `0`，而备选通道设为 `1` 或 `3`），且目标仓已通过双侧出机门时，路由器会优先选中该原生 Agy 云端通道。

```json
{
  "lanes": [
    {
      "id": "example-lane",
      "agent": "agy",
      "account_lane": "agy",
      "placement": "agy_cloud",
      "priority": 0,
      "key": "direct",
      "status": "live",
      "entry": "/path/to/agy-dispatch.sh",
      "submit_point": "remote_dispatch_invoked",
      "reject_codes": [17, "REJECTED_PREFLIGHT"],
      "probe": "agy"
    }
  ]
}
```

### 8.4 宿主机 `worktree` 必须为专用 Orca worktree（严禁指向已注册仓库）

- 宿主机 `worktree` 选择器必须包含绝对路径（绝对路径、`path:<绝对路径>` 或 `id:<project-id>::<绝对路径>`）；派发前会在实际运行脚本的宿主机检查该目录是否为 Git 工作树根目录并读取校验工作树内 `AGENTS.md` 的规则摘要（有 `host` 时经非交互 SSH，无 `host` 时在本机检查）。非绝对选择器会在派发前失败即关闭拒绝（`rules_digest_unverifiable_remote_selector`）；`remote_worktree_not_git` 表示该路径不是工作树根目录，`rules_file_unreadable` / `rules_digest_mismatch` 表示 `AGENTS.md` 不可读或与期望摘要不一致，`remote_worktree_preflight_failed` / `remote_worktree_preflight_timeout` 表示未能完成检查。以上任一检查失败均不会启动任务或记为已提交。
- `remote_push_or_verify_failed`（退出码 23）表示 `where: local` 的任务克隆推送失败，或推送后远端分支未通过核验。该原因码不包含原始输出；在宿主机用保留的克隆检查已有分支状态和已配置的非交互写权限，不要盲目重派。
- 原生 Agy 云端派发时，宿主机 `remote_dispatch_by_lane.<lane>.worktree`（或继承自 `remote_dispatch.worktree`）所指的 Orca 工作区选择器（如 `id:<project-id>::<path>`）**必须是一个专用于云端派发终端的独立 Orca worktree**，**绝不能**指向 `local-exec.json` 中 `repos["owner/name"]` 已注册的主仓库检出目录。
- 原因：`agy-dispatch.sh` 会在 `--worktree` 指定的 Orca 工作区中创建终端并运行 `agy --remote-agent`。复用已注册主仓会与本机写者/审查者的工作树隔离与 `preflight` 路径校验冲突，也容易引入脏工作树或终端竞争；使用专用 Orca worktree 可确保云端派发终端与本地仓库检出完全隔离。

### 8.5 `remote-a` 经 Orca 受监督 worker 跑 Codex 与 Grok（`orca_remote`，实验性 / Experimental）

> **实验性路径（Experimental）**：`remote-a` 经 Orca 受监督 worker CLI 运行 `codex`/`grok` 当前为实验性功能（see the follow-up issue linked from PR #38）。默认关闭；仅当 `WORKRO_CONFIG_DIR/local-exec.json` 顶层 `orca` 块显式设置 `"enabled": true` 时才放行，否则 `route` 保持返回 `remote_a_orca_unconfigured`，且派发（submit）、回收（collect）、回执（report）与释放（release）入口均不可达。

`remote-a` 上的 `agy` 仍保持经 `agy-dispatch.sh` 派发不变；当 `WORKRO_CONFIG_DIR/local-exec.json` 存在合法的顶层 `orca` 对象且显式 `"enabled": true` 时，`remote-a` 上的 `codex` 与 `grok` 会经由 Orca 受监督 worker CLI（`worker-start --on <environment>` / `worker-show --environment <environment>` / `worker-release --environment <environment>`，全程参数数组无 shell）派发、轮询与释放，`claude` 与 `cursor` 仍保持排除。缺少配置、未启用（`"enabled": false` 或省略）或畸形配置时，`route.remote_dispatch_exclusion`、`workro doctor` 与 Orca 入口（submit/collect/report/release）统一失败关闭报 `remote_a_orca_unconfigured`。

`local-exec.json` 的 `orca` 块字段（仅允许下列键，未知键失败关闭）：

| 键 | 是否必填 / 默认值 | 说明与校验规则 |
|---|---|---|
| `enabled` | 必填布尔值（默认 `false`） | 实验性硬门开关，必须为布尔值且显式设为 `true` 才允许进入 `remote-a` Orca 路径；省略或 `false` 时返回 `remote_a_orca_unconfigured`，非布尔值报 `invalid_orca_enabled` |
| `command` | 必填 | Orca CLI 命令名（如 `"orca"`）或绝对可执行路径；禁止 shell/解释器启动器、相对路径与空白 |
| `environment` | 必填 | 传给 `worker-start --on <environment>` 以及 `worker-show --environment <environment>` / `worker-release --environment <environment>` 的远端环境名（禁止 `"local"`），并持久化记录在账本 `submit` 事件中用于回收绑定校验 |
| `repo_selectors` / `repo_selector` | 至少一项必填 | 传给 `--repo <selector>` 的 Orca 仓选择器（`id:<project-id>` 或 `name:<name>`）；优先按 `repo_selectors[<owner/name>]` 查找，缺项回退 `repo_selector` |
| `agents` | 必填 | 允许在 `remote-a` 经 Orca 运行的非空去重列表，仅允许 `"codex"` 与 `"grok"` 的子集 |
| `worker_identity` | 必填 | 中性提交身份对象 `{"name": "...", "email": "..."}`，写入任务 spec 指示远端 worker 提交身份，绝不写入命令行或账本 |
| `poll_interval_s` | 可选（默认 `15`） | `worker-show` 轮询间隔秒数（`0 < v <= 3600`），受总回收截止时间约束 |
| `timeouts` | 可选 | 超时配置对象，仅允许 `submit_s`（默认 `120`）、`poll_s`（默认 `30`）、`collect_s`（默认 `5400`）、`release_s`（默认 `30`） |
| `base` | 可选 | 默认基线引用（未指定时回退节点 `base` / `dispatch.base_sha`） |

通用配置占位示例（`local-exec.json` 片段）：

```json
{
  "orca": {
    "enabled": false,
    "command": "orca",
    "environment": "remote-a-env",
    "repo_selectors": { "owner/name": "id:proj-remote-demo" },
    "agents": ["codex", "grok"],
    "worker_identity": { "name": "Workro", "email": "workro@localhost" },
    "poll_interval_s": 15,
    "timeouts": { "submit_s": 120, "poll_s": 30, "collect_s": 5400, "release_s": 30 }
  }
}
```

- **派发前最终策略门控与修改窗口说明**：每次调用 Orca `worker-start` 子进程前，派发器先完成所有环境构造、参数与 spec 准备，再在最终门控中依次复核账本 `data_level`、`local-exec.json` 的 `orca` 配置（启用开关、环境名、允许 agent、命令与仓选择器），最后读取并比对 `repo-policy.json` 策略快照作为启动子进程前的最后一个操作（其后仅传递参数给子进程调用）。该顺序将 TOCTOU 窗口压缩至**单次文件读取的残余窗口**，但文件系统层面仍存在这一个文件读取窗口；因此运维变更 `repo-policy.json`（尤其是将仓切换回 `local_only`）时，**必须仅在设置云端暂停文件（cloud pause file）暂停云端派发之后再修改策略文件**。
- **回收与环境绑定规则**：`submit` 事件持久化记录派发时的 Orca 环境与尝试标记（`orca_env:<environment>;attempt_task=<0|1>`，分隔符不与合法环境名冲突；读取时兼容旧版 `:attempt_task` 后缀），`collect_remote` 严格按提交记录的 `placement`/`agent` 与环境执行（绝不跨 Agy 与 Orca 路径，若当前配置环境变化则直接失败关闭报 `orca_environment_changed`）。单次回收内所有 `worker-show --environment <environment>`、`git ls-remote` 与 `worker-release --environment <environment>` 共用同一截止时间，每次启动子进程前均复核并按剩余时间预算收紧超时；`worker-show` 返回的 `dispatchId` 必须与记录句柄一致，`stage: "server_record"` 或非布尔 `waitingOnHuman`（如 `"unknown"`）记为非终态 `unknown` 并在截止时间内继续轮询（绝不判成功也不释放，超时按 `collect_timeout` 结束且不释放）；`waitingOnHuman: true` 记为非终态可续收回执且不释放 worker（若终态与 `waitingOnHuman: true` 矛盾，则在截止时间内继续轮询而非单次退出，超时则按 `collect_timeout` 结束且不释放）；完成后只信任 `git ls-remote` 读出的 `refs/heads/workro/<task>` 提交 SHA（绝不信任 `lastReport`，`workro report` / `exec_local.record_worker_report` 一律拒绝远端执行并报 `remote_collect_required` 或未启用时的 `remote_a_orca_unconfigured`），且仅在 SHA 核验成功或 worker 终态失败后调用 `worker-release --environment <environment>`（记入 `worker_release`）。已验证失败且释放成功后通过 `release(status="attempt_failed")` 与 `worker_release(status="released")` 原子释放认领与槽位（若回收进程在落盘 `worker_release(status="released")` 后崩溃而缺少后续 `receipt`/`release`，下次加载账本、`workro next`、`workro collect` 或 `bin/workro-run` 会幂等补全一次并释放认领，可正常使用 `bin/workro-run --retry-failed` 重试下一 attempt）；若失败 worker 的 `worker-release` 瞬时失败，则记 `state="release_pending"` / `status="release_failed"` 并保持占槽与认领，下次 `workro collect <node>` 或 `bin/workro-run` 续跑会自动重试 `worker-release`，确认释放后立即释放槽位与认领（如远端 worker 已被人工经 `orca orchestration worker-list` 确认不存在且无法再调 `worker-release`，运维可显式追加带同 `node`/`attempt`/`fence`/`sample_ref` 的 `worker_release(status="operator_override")` 与 `release(status="operator_override")` 事件作为受控人工覆写释放槽位）。
- **`orca_submit_unknown` 运维处置（不做自动对账）**：当 `worker-start` 超时、被信号中止或返回不确定结果时，引擎将该 attempt 记为终态失败（原因 `orca_submit_unknown`，账本记录观测到的 `dispatchId`（如有）与 Orca 环境 `orca_submit_unknown:env=<environment>`），**绝不重提该 attempt**，并通过正常终态失败记账释放槽位（不影响并发上限、后续新 attempt 与 `bin/workro-run --retry-failed` 续跑）。由于请求可能已抵达远端并留下正在运行的 worker，运维人员在重试前应先执行 `orca orchestration worker-list --on <environment> --json` 核查远端是否有对应任务残留 worker；若存在，可用 `orca orchestration worker-show --environment <environment> --dispatch <id> --json` 确认状态并按需执行 `orca orchestration worker-stop --environment <environment> --dispatch <id>` / `worker-release --environment <environment> --dispatch <id>`。

## 9. Cursor 云端落点（`cursor_cloud`）

`cursor_cloud` 是由 `src/workro/cursor_cloud.py` 实现的薄适配落点：`workro dispatch`（`dispatch.py`）在路由到 `placement == "cursor_cloud"` 时调用 `cursor_cloud.execute_cursor_cloud`，`workro collect <node>`（`cli.py`）调用 `cursor_cloud.collect_cursor_cloud`。

### 9.1 运维配置键与入口约束（`cursor_cloud.load_cursor_cloud_config`、`cursor_cloud._valid_script`）

`cursor_cloud` 从 `WORKRO_CONFIG_DIR/local-exec.json` 的顶层 `cursor_cloud` 对象读取以下运维键（同时通过 `exec_local.load_local_exec_config` 读取 `repo_push_urls`、`repos` 与 `entries.git_cmd`）：

| 键 | 是否必填 / 默认值 | 说明与校验规则 |
|---|---|---|
| `dispatch_script` | 派发必填（`require_script=True`）；回收可选（`require_script=False`） | 已安装的 Cursor 派发脚本绝对路径（占位示例 `/path/to/cursor-dispatch.sh`）。经 `cursor_cloud._valid_script` 与 `remote_adapter.validate_entry_path` 校验：必须为绝对路径、不含 `..`、不是 shell/解释器启动器、不含密钥形态；路径祖先不得含符号链接（仅放行解析到 `/private/...` 的系统符号链接 `/tmp`、`/var`、`/etc`）；`os.lstat` 必须为常规文件（`S_ISREG`，拒绝符号链接及非普通文件），且 `check_exec=True` 时须具备可执行权限 |
| `base` | 可选（默认 `None`） | 派发前用于解析起始提交并核验已提交 `AGENTS.md` 摘要的基线分支/引用标识（优先级：`node["base"]` > `cursor_cloud.base` > `dispatch.base_sha`，经 `remote_dispatch._valid_tok` 校验）；实际传给脚本 `--base` 的是已核验的不可变起始提交 SHA（`start_sha`），而非可变分支名 |
| `wait_timeout_s` | 可选（默认 `5400.0`，即 `DEFAULT_WAIT_TIMEOUT_S`） | 回收阶段等待远端分支头稳定的超时秒数，须为 `0 < v <= 86400.0` 的数值（拒绝布尔值） |
| `poll_s` | 可选（默认 `15.0`，即 `DEFAULT_POLL_S`） | 回收阶段 `git ls-remote` 轮询间隔秒数，须为有限数值且 `0 < v <= 3600.0`（拒绝布尔值） |

通用配置占位示例（`local-exec.json` 与 `lanes.json` 片段）：

```json
// local-exec.json
{
  "repos": { "owner/name": "/path/to/repo" },
  "repo_push_urls": { "owner/name": "https://github.com/owner/name.git" },
  "cursor_cloud": {
    "dispatch_script": "/path/to/cursor-dispatch.sh",
    "base": "main",
    "wait_timeout_s": 5400,
    "poll_s": 15
  }
}
```

```json
// lanes.json（片段）
{
  "id": "example-cursor-lane",
  "agent": "cursor",
  "account_lane": "cursor",
  "placement": "cursor_cloud",
  "priority": 1,
  "key": "direct",
  "status": "live",
  "entry": "/path/to/cursor-dispatch.sh",
  "submit_point": "cursor_cloud_dispatch_invoked",
  "reject_codes": [2, 3, 4, 8, 64, 65, 66],
  "probe": "cursor"
}
```

派发前附加约束（`cursor_cloud.execute_cursor_cloud`、`cursor_cloud._valid_cursor_model`、`cursor_cloud._compose_prompt`）：

- 仅允许 `placement == "cursor_cloud"`、`agent == "cursor"`（对应 `route.BASE_AGENT_ALLOWED_PLACEMENTS`），且 `model` 须以 `composer` 或 `grok` 开头（大小写不敏感）且不含 `fast`。
- 要求 `data_level == "normal"`（受 `remote_dispatch._is_restricted` 拦截即拒派）、目标仓具有合法 `repo_push_urls[repo]` 与非全零合法 `base_sha`（`cursor_cloud._valid_sha`）。
- 提示词若在前 20 行缺少非空非裸「不涉及」的 `真实样本：` 声明行，`cursor_cloud._compose_prompt` 会自动补齐默认行（`DEFAULT_SAMPLE_LINE`）。

### 9.2 无 Shell 直接调用与执行隔离（`cursor_cloud._run_script`、`cursor_cloud.execute_cursor_cloud`）

- **无 Shell 直接执行**：`cursor_cloud._run_script` 直接使用 `subprocess.run(list(argv), ...)`（`shell=False`）调用已安装的 Cursor 派发脚本，不经过任何 shell 解析；参数顺序为 `[dispatch_script, "--repo", repo, "--task", task, "--prompt-file", spec_file, "--model", model, "--base", start_sha, "--purpose", eff_purpose]`，其中 `--base` 始终传入已完成 `AGENTS.md` 摘要核验的不可变起始提交 SHA（`start_sha`）。
- **执行前 inode 复核**：`execute_cursor_cloud` 在写入 spec/claim 前以 `os.lstat` 记录脚本 `(st_dev, st_ino)`，`_run_script` 在启动子进程前再次调用 `_valid_script` 并复核 `(st_dev, st_ino)` 一致，防止派发前脚本被替换为符号链接或其他文件。
- **显式环境变量白名单**：`cursor_cloud._clean_env` 仅透传 `_ENV_ALLOW`（`PATH`、`HOME`、`TMPDIR`、`LANG` 与 `LC_ALL`/`LC_CTYPE`/`LC_COLLATE`/`LC_MESSAGES`/`LC_MONETARY`/`LC_NUMERIC`/`LC_TIME`），不透传宿主凭据变量；argv 亦禁止 NUL 与密钥形态（`secret_in_argv`）。
- **写前独占声明与派前头探测**：调用脚本前会在 `<state_dir>/cursor_claims/` 独占写入 `in-flight.json`（崩溃残留声明以 `prior_attempt_pending_claim` 拦截重复派发），并先用 `cursor_cloud._poll_ls_remote`（`strict=True`）精确查询 `refs/heads/workro/<task>` 记录 `pre_head`；成功时将 `owned_files`、`base_sha`、`pre_head` 写入 `<state_dir>/cursor_meta/`，并在账本 `submit` 事件的 `reason` 记 `pre_head:<sha>` 或 `pre_head:absent`。返回结果与账本均不写入 `spec_file` 绝对路径。
- **标准输出解析（`cursor_cloud._parse_dispatch_stdout`）**：仅解析 stdout 最后一个非空行，要求严格包含 `agent=<id>`、`branch=workro/<task>`（精确匹配期望分支）与 `url=http(s)://...`。

### 9.3 退出码映射与重试策略（`cursor_cloud._EXIT_REASONS`、`cursor_cloud._failure_reason`、`cursor_cloud.execute_cursor_cloud`）

| 脚本退出码 / 情形 | 映射原因码 | 账本与状态 | 是否可重试与处置 |
|---|---|---|---|
| 启动前 `entry_exec_failed` | `cursor_cloud_exec_failed` | 记 `receipt`（`state: "before_submit_point"`, `status: "before_submit_point"`），释放 claim 与 prompt 文件 | 可重试（`retryable: true`，`slot_kept: false`）；检查脚本路径与权限后重试 |
| `0`（stdout 解析通过） | `submitted`（`submit.reason` 记 `pre_head:...`） | 写 `claim(write_ahead)` + `submit(submitted)`，释放 claim | 正常进入 `workro collect <node>` 等待回收 |
| `8`（且 stdout 无有效 `agent`） | `cursor_cloud_rate_limit` | 记 `receipt`（`state: "before_submit_point"`, `status: "backpressure"`, `exit_code: 8`），释放 claim 与 prompt 文件 | **唯一可重试脚本退出码**（`_RETRYABLE_CODES = {8}`）：重试时通过 `remote_dispatch._cloud_task(task_id, attempt_id + prior_n)` 自动生成带 attempt 后缀的分支 `workro/<task>-attempt-<n>`；单节点上限 **`MAX_RETRIES_PER_NODE = 3`**（由 `cursor_cloud._prior_retries` 统计），第 3 次失败后 `retryable` 置为 `false`，继续派发零写入拒绝并报 `cursor_cloud_retry_cap` |
| `9` | `cursor_cloud_network` | 写 `claim(write_ahead)` + `submit(submitted)` + `unknown_submitted`（`status: "needs_you"`, `exit_code: 9`） | **不可重试（需人工介入）**：网络错误发生在发请求之后，远端可能已创建代理；保持槽位锁定（`slot_kept: true`），严禁直接重新 `dispatch`，须人工核实远端状态 |
| `2` | `cursor_cloud_env` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，排查脚本运行环境与密钥文件后人工处置 |
| `3` | `cursor_cloud_quota` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，检查 Cursor 额度/窗口后人工处置 |
| `4` | `cursor_cloud_auth` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，检查认证凭据后人工处置 |
| `5` | `cursor_cloud_http` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，人工核实远端是否已受理 |
| `6` | `cursor_cloud_not_json` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，人工核实远端接口响应 |
| `7` | `cursor_cloud_missing_id` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，人工核实远端代理是否已创建 |
| `10`（且 stdout 为空） | `cursor_cloud_refused` | 记 `receipt`（`state: "before_submit_point"`, `status: "submit_not_started"`, `exit_code: 10`），释放 claim 与 prompt 文件，返回 `before_submit_point`（`slot_kept: false`） | 供应方明确拒绝了创建请求；该节点避开此通道，运行自动换下一个通道，`--retry-failed` 也不再提供此通道 |
| `64`（且 stdout 为空） | `cursor_cloud_usage` | 记 `receipt`（`state: "before_submit_point"`, `status: "submit_not_started"`, `exit_code: 64`），释放 claim 与 prompt 文件，返回 `before_submit_point`（`slot_kept: false`） | 该节点避开此通道，运行自动换下一个通道；排除脚本参数/提示词/共用结尾校验失败原因后用 `bin/workro-run --retry-failed` 续跑，会重新提供此通道，普通续跑不会 |
| `65`（且 stdout 为空） | `cursor_cloud_secret_shape` | 记 `receipt`（`state: "before_submit_point"`, `status: "submit_not_started"`, `exit_code: 65`），释放 claim 与 prompt 文件，返回 `rejected`（`slot_kept: false`） | 问题在任务内容而非通道，运行停止，不把同一提示词交给其他通道；清除提示词或 `--purpose` 中的密钥形态后再处理 |
| `66`（且 stdout 为空） | `cursor_cloud_egress_gate` | 记 `receipt`（`state: "before_submit_point"`, `status: "submit_not_started"`, `exit_code: 66`），释放 claim 与 prompt 文件，返回 `before_submit_point`（`slot_kept: false`） | 该节点避开此通道，运行自动换下一个通道；改正出机门仓库策略或上云清单后用 `bin/workro-run --retry-failed` 续跑，会重新提供此通道，普通续跑不会 |
| `10`/`64`/`65`/`66`，但 stdout 有任何输出（只有空白也算） | 同上各码 | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 输出与退出码矛盾，不可自动重试，人工核实远端是否已创建代理 |
| 其他非零退出码 | `cursor_cloud_nonzero_after_submit` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，附带经 `remote_dispatch._scrub_stderr_tail` 脱敏的 stderr 尾行，需人工核查 |
| 退出 `0` 但 stdout 畸形 / 运行器异常（`timeout`/`output_too_large`/`invalid_utf8`/`exec_error`/`runner_error`） | `missing_cursor_*` / `invalid_cursor_*` / `cursor_cloud_<run_err>` | `unknown_submitted`（`status: "needs_you"`, `slot_kept: true`） | 不可自动重试，需人工核实远端是否已创建代理 |

### 9.4 回收轮询与临时裸仓预检（`cursor_cloud.collect_cursor_cloud`、`cursor_cloud._poll_ls_remote`、`cursor_cloud._verify_branch`）

1. **零仓库上下文轮询与连续稳定头判定（`cursor_cloud._poll_ls_remote`）**：
   - 在独立临时目录中以最小隔离环境（`cursor_cloud._git_env`：`GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`、`GIT_CEILING_DIRECTORIES`、不继承 `GIT_DIR`）按 `poll_s` 间隔执行 `git -c protocol.ext.allow=never ls-remote -- <repo_push_url> refs/heads/<branch>`。若临时目录落入任何已注册仓库或 git 工作树/裸仓，直接零写入拒绝并报 `tmpdir_inside_repo`。
   - 仅接受精确单行 `<sha>\trefs/heads/<branch>` 且 SHA 为合法非全零值（`cursor_cloud._valid_sha` 拒绝 40/64 位全零 null OID 与诱饵引用）。
   - 必须**连续两次轮询观测到相同 SHA**（`sha == prev_sha`）才视为头已稳定；若在 `wait_timeout_s` 内未稳定，则记可重收 `receipt`（`state: "retryable_failed"`、`status: "backpressure"`、`reason: "cursor_cloud_collect_timeout"`、`exit_code: 124`，`cli.py` 输出 `retryable: true`），保持原提交绑定，可稍后重跑 `workro collect <node>`。
2. **陈旧头拒绝（`cursor_stale_head`）**：
   - 将稳定后的 `commit_sha` 与 `stale_shas` 比对：包含派发前记录的 `pre_head`，以及非审查节点（`node_type != "review"`）的派发 `base_sha`。命中即拒绝并写入终态失败回执 `cursor_stale_head`（若后续在临时裸仓拉取到的头与 `commit_sha` 不一致亦报 `cursor_stale_head`）。
3. **`<state_dir>/cursor_scratch/` 临时裸仓拉取与校验（`cursor_cloud._verify_branch`）**：
   - 在 `<state_dir>/cursor_scratch/` 下创建权限 `0700` 的临时目录（同样校验不落入任何注册仓库或 git 目录，否则拒收 `tmpdir_inside_repo`；结束时由 `TemporaryDirectory` 自动清理），初始化裸仓 `git init --bare -q` 并仅拉取目标分支（`git -c protocol.ext.allow=never fetch --no-tags -- <url> +refs/heads/<branch>:refs/heads/fetched`；拉取失败记 `cursor_fetch_failed`）。
   - **祖先关系校验（`cursor_head_not_descendant`）**：验证 `refs/heads/fetched^{commit}` 指向 `commit_sha`，并运行 `git merge-base --is-ancestor <base_sha> <commit_sha>`，强制要求远端分支头必须源自派发时的 `base_sha`；否则写终态失败回执 `cursor_head_not_descendant`。
   - **改动范围校验（`cursor_out_of_scope`）**：运行 `git -c core.quotepath=off diff --no-renames --name-only -z <base_sha>..<commit_sha>`，逐条用 `accept._is_forbidden_git_config_path` 与 `accept.path_within_owned_files` 核验所有改动路径均落在 `owned_files` 内且不触碰禁止的 git 配置路径（关闭重命名检测防止域外重命名绕过）；任一越界或 diff 异常均写终态失败回执 `cursor_out_of_scope`。
4. **预检全部通过**：写入终态成功回执 `receipt`（`state: "completed"`、`status: "completed"`、`reason: "pushed"`、`exit_code: 0`、`branch` 与 `commit`）。

### 9.5 `cursor_cloud` 原因码总览

| 阶段 / 类别 | 原因码 | 账本影响与运维要点 |
|---|---|---|
| 配置加载与脚本校验（`load_cursor_cloud_config` / `_valid_script`） | `missing_exec_config`、`invalid_exec_config`、`missing_cursor_cloud_config`、`missing_cursor_dispatch_script`、`invalid_cursor_dispatch_script`、`cursor_dispatch_script_not_executable`、`invalid_cursor_base`、`invalid_wait_timeout_s`、`invalid_poll_s` | 零写入拒派 / 拒收；核对 `local-exec.json` 的 `cursor_cloud` 字段，确认脚本为非符号链接的常规可执行文件且路径不含非法符号链接祖先 |
| 派发前参数 / 安全 / 策略拒派（`execute_cursor_cloud`） | `invalid_timeout`、`invalid_cursor_placement`、`invalid_cursor_agent`、`invalid_cursor_model`、`ledger_unreadable`、`data_level_local_only`、`missing_repo`、`missing_base_sha`、`missing_push_url`、`invalid_purpose`、`cursor_cloud_retry_cap`、`prior_attempt_pending_claim`、`state_dir_inside_git_work_tree`、`path_escapes_state_dir`、`spec_setup_failed`、`secret_in_argv`、`tmpdir_inside_repo`、`cursor_precheck_ls_remote_failed`、`cursor_precheck_invalid_ref` | 零写入拒派；按码核对 `agent`/`model`（仅 `composer*`/`grok*` 且禁 `fast`）、`data_level`、`repo_push_urls`、`TMPDIR` 隔离、遗留 claim、单节点 3 次退避上限或派前 `ls-remote` 可达性 |
| 派发执行退避与异常（`execute_cursor_cloud` / `_run_script` / `_parse_dispatch_stdout`） | 可重试：`cursor_cloud_exec_failed`、`cursor_cloud_rate_limit`（退出码 `8`）；<br>未提交、换下一个通道（stdout 为空）：`cursor_cloud_refused`（`10`）、`cursor_cloud_usage`（`64`）、`cursor_cloud_egress_gate`（`66`）；<br>未提交、运行停止（stdout 为空）：`cursor_cloud_secret_shape`（`65`）；<br>不可重试（`unknown_submitted`）：`cursor_cloud_env`（`2`）、`cursor_cloud_quota`（`3`）、`cursor_cloud_auth`（`4`）、`cursor_cloud_http`（`5`）、`cursor_cloud_not_json`（`6`）、`cursor_cloud_missing_id`（`7`）、`cursor_cloud_network`（`9`）、stdout 有输出的 `10`/`64`/`65`/`66`、`cursor_cloud_nonzero_after_submit`、`cursor_cloud_timeout`、`cursor_cloud_output_too_large`、`cursor_cloud_invalid_utf8`、`cursor_cloud_exec_error`、`cursor_cloud_runner_error`、`cursor_cloud_error`、`missing_cursor_output`、`invalid_cursor_output`、`missing_cursor_agent`、`invalid_cursor_agent`、`missing_cursor_branch`、`invalid_cursor_branch`、`missing_cursor_url`、`invalid_cursor_url` | 仅 `cursor_cloud_exec_failed` 与退出码 `8`（`cursor_cloud_rate_limit`，上限 3 次）释放槽位并允许重试；退出码 `10`、`64`、`65`、`66` 且 stdout 为空时证明没有提交，同样释放槽位，其中以 `64` 或 `66` 拒绝的通道在 `--retry-failed` 时重新提供；其余（含退出码 `9` `cursor_cloud_network`）一律进入 `unknown_submitted` 锁定槽位等待人工核实 |
| 回收前拒收（`collect_cursor_cloud`） | `not_submitted`、`invalid_timeout`、`invalid_poll_s`、`invalid_collect_args`、`state_dir_inside_git_work_tree`、`missing_push_url`、`tmpdir_inside_repo`、`invalid_cursor_meta`、`missing_base_sha`、`missing_owned_files`、`invalid_owned_files`、`unknown_submitted`、`already_collected` | 零写入拒收；核对提交记录、`<state_dir>/cursor_meta/`、`owned_files`、`repo_push_urls` 与 `TMPDIR` 不在仓库内 |
| 回收结果与裸仓预检（`collect_cursor_cloud` / `_verify_branch`） | 成功：`pushed`；<br>可重收超时：`cursor_cloud_collect_timeout`（`exit_code: 124`，`backpressure`）；<br>终态预检失败：`cursor_stale_head`、`cursor_fetch_failed`、`cursor_head_not_descendant`、`cursor_out_of_scope`（`exit_code: 1`，`failed`） | `cursor_cloud_collect_timeout` 可直接重跑 `workro collect <node>`；四项裸仓预检失败会写入终态 `failed` 回执，需排查远端分支提交后再处理 |

## 10. 安全自动合并（`automerge` v1 边界与人工兜底）

运行 `python -m workro.signature_request --repo OWNER/REPO --pr NUMBER --head SHA --risk RISK` 可核验已审查的 PR 头提交，风险取值为 `small`、`normal` 或 `high`。命令输出一行 JSON。`state` 为 `signed` 表示签名通过（退出码 0），`awaiting_signature` 表示等待签名（退出码 20）。等待时，命令检查当前账号是否已为该头提交留言，缺少留言才请求签名。写入未获确认时另有 `request_unconfirmed: true`，重跑会重新查询。退出码 3 表示 `rejected`（签名状态为失败或错误）、`invalid_signature`（签名者身份未通过核验）、`head_moved`（头提交已变）、`pr_not_open`（PR 已关闭或合并），或其他原样返回的拒绝码。评论仅作通知，所有门禁都独立核验签名，不读取评论。

`src/workro/automerge.py`（由 `bin/workro-run` 在开出 PR 后调用）在 v1 阶段**仅允许自动合并不可执行的纯文档 PR**：

- **严格白名单准入**：仅当 `merge-base(main, tip)..tip`（及合并后 `main..HEAD`）内**所有**变更文件均为普通不可执行文件（git mode `100644`），经 Unicode NFC 与 casefold 归一化后全部位于 `docs/` 下且扩展名属于 `.md`/`.txt`/`.png`/`.jpg`/`.jpeg`/`.gif`/`.svg`/`.webp`，同时排除行为输入文件（`docs/model-info.md`、`README.md`、根目录 `CLOUD_ASK.md`）与 `accept-policy.json` 中只增不减的 `high_risk_paths` 附加排除清单时，才允许自动合并。
- **改动代码的 PR 必须人工合并**：在具备真正沙箱化测试套件之前，任何涉及源码、脚本、测试、构建/配置文件、符号链接（`120000`）、子模块（`160000`）或可执行位/模式变更的 PR 都会以 `auto_merge_not_eligible:<reason>` 拒绝并保留人工合并。
- **仅经远端测试套件执行**：合并前全量测试仅通过 `remote_suite.run_remote_suite` 对精确合并树（`HEAD^{tree}`）执行，不再在本机执行任何 `full_suite` 命令（无回退）；若 `remote_suite` 未配置或不可用，直接以 `auto_merge_suite_unavailable` 停止。合并前后的 `git`/`gh` 操作在预先建立、权限 `0700` 且校验为空的后置独立目录中完成，且始终使用 `gh pr merge --squash --match-head-commit`（绝不使用 `gh --auto`）。
- **账本全量记账**：每次决策均向 `<state_dir>/ledger.jsonl` 追加 `type: "merge"` 事件，状态为 `merged`、`off`、`not_eligible`（附 `reason`）或 `stopped`（附 `reason`）；某仓库自动合并失败不会导致后续开关为 `off` 的仓库任务误报失败。

## 11. 网关只读快照与影子对账（`gateway_snapshot`）

`src/workro/gateway_snapshot.py` 提供只读、影子模式的网关额度、模型清单与用量快照及对账入口，**不接入 `route` 或 `dispatch`，也不执行任何自动处置**：

- **配置与抓取（`fetch_snapshot` / `load_gateway_snapshot_config`）**：从 `WORKRO_CONFIG_DIR/config.json` 读取 `gateway_argv`（参数数组）或既有 `gateway_cmd`（单路径，均拒绝 shell/解释器启动器与相对路径），无 shell 直接执行 `quota --json`、`models` 与 `usage --csv --last <window>`，强制超时与输出字节上限。可选配置键包括 `gateway_gateways`（未设时回退 `gateway_prefix`）、`gateway_not_providers`、`gateway_channel_of`、`gateway_subscription_providers`、`gateway_usage_window`（默认 `24h`）、`gateway_origin`、`gateway_timeout_s` 与 `gateway_max_output_bytes`。
- **未知即失败关闭**：任一数据源超时、退出非零、输出超限、非 UTF-8、JSON/CSV 畸形或配置非法时，该源在 `sources.<name>` 记 `status: "unknown"`（`quota` 产出显式 `source: "unknown"` 行，`models`/`usage` 为 `null`），**绝不**报告为零用量或额度充足；输出字符串统一脱敏邮箱形态。
- **按量 / 订阅用量核验（`summarize_usage`）**：纯函数按服务商汇总调用次数与花费，并按配置的 `subscription_providers` 拆分 `subscription` 与 `paid`（含 `zero_paid_calls`），供运维核验 Codex 等工作流是否全部落入订阅服务商且零按量调用；当 `usage` 为 `null` 或畸形时返回 `status: "unknown"` 与 `zero_paid_calls: null`。
- **影子对账（`compare_with_legacy`）**：无 CLI 纯函数，将原生快照与旧采集脚本产出的行按 `(channel, account, window)`（亦可选 `section="models"` / `"usage"`）逐项比对，输出 `status`（`match` / `diff` / `unknown`）、`only_in_snapshot`、`only_in_legacy`、`value_diffs` 与 `duplicates`，不做任何自动写入或切换。

配置占位示例（`WORKRO_CONFIG_DIR/config.json` 片段）：

```json
{
  "gateway_cmd": "/path/to/gateway",
  "gateway_prefix": "gw-local",
  "gateway_usage_window": "24h",
  "gateway_subscription_providers": ["sub-provider"]
}
```
