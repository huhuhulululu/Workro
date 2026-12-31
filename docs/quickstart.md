# Workro 快速上手

用 `bin/workro-run` 端到端跑通一条任务（本机或非本机写者）的最小配置与命令。下文路径、仓名、主机与账号均为占位符；键名与参数以当前 `main` 代码为准。

## 1. 环境、安装与目录边界

- 依赖：Python 3.9+（仅标准库）、`git`、本机 `orca` CLI（预检与本机派单必填）、`gh` CLI（开 PR 必填）。
- 安装与初始化：从源码目录安装 CLI（`workro` 与 `aro` 等价），初始化运维配置目录模板并执行自检：
  ```sh
  python3 -m pip install --no-deps .
  workro --version
  workro init --config-dir /path/to/workro-config
  workro doctor --config-dir /path/to/workro-config
  # 次级主机（无本机网关命令时）自检：
  workro doctor --config-dir /path/to/workro-config --role secondary --no-gateway-exec
  ```
- **`workro init` 写入的模板 vs 操作者自备文件**：`init` 会把打包目录 `config/` 下全部 **8** 个 JSON 模板复制到运维配置目录：`lanes.json`、`limits.json`、`routing.json`、`repo-policy.json`、`capacity.example.json`、`live-board.example.json`、`local-exec.example.json`、`accept-policy.example.json`。**不会**直接写出带本机仓库路径的 `local-exec.json`、验收策略 `accept-policy.json` 或可选的 `legacy-repo-policy.json`；前两者（`local-exec.json` 与 `accept-policy.json`）通常从同目录的 `.example.json` 复制并编辑（亦可从现有运维备份拷贝）。`repo-policy.json` 可通过 `legacy_policy_path` 引用同目录下的可选 `legacy-repo-policy.json`（见下文最小示例）。`init` 完成后立即运行 `workro doctor --config-dir <cfg>` 返回 JSON 中 `"ok": true`（退出码 `0`），并附带环境搭建 **warn** 类告警：在未配置 `WORKRO_CAPACITY_SCRIPT` 或 `entries.capacity_script` 时有 `capacity_source_missing`；存在 `local-exec.example.json` 但尚无 `local-exec.json` 时有 `setup_local_exec_missing`；存在 `accept-policy.example.json` 但尚无 `accept-policy.json` 时有 `setup_accept_policy_missing`。复制并填好 `local-exec.json` 与 `accept-policy.json` 后，上述 setup 告警会消失；容量脚本仍须单独配置。发起真实派发前须完成这些步骤（及可选 `legacy-repo-policy.json`），再自检直至无阻塞项。
- 运维配置目录：由 `--config-dir` 或 `WORKRO_CONFIG_DIR` 指定，默认 `~/.config/workro`。所有配置文件须为常规文件，禁止符号链接与 `..`，且目录不得落在 Workro 仓检出内；运行时**不会**回退到仓内 `config/`。
- 状态目录：由 `--state-dir` 或 `WORKRO_STATE_DIR` 指定，默认 `<config_dir>/state`，且**必须在任意 git 工作树之外**。

## 2. 运维配置目录必填文件与键

| 文件 | 代码读取的必填 / 关键字段 | 说明 |
|---|---|---|
| `local-exec.json` | `repos`（`{"owner/name":"/path/to/repo"}`）、`repo_selectors`（`{"owner/name":"id:proj-1"}`）、`repo_push_urls`（`{"owner/name":"https://github.com/owner/name.git"}`）；可选 `push_credential`（`host`/`helper`/可选 `env_passthrough`）、`entries`（`orca_cmd`/`git_cmd`/`capacity_script`/`local_non_repo`）、`agents`、`worktree_selectors`；非本机写者按落点配置 `remote_dispatch` / `remote_dispatch_by_lane`（含 `codex-cloud` 隔离 `CODEX_HOME` 与 `worker_identity`）、`orca`（`remote-a` 受监督 worker 及 `oauth_remote_accounts`）、`cursor_cloud`、`claude_cloud` | `bin/workro-run` 预检要求 `repos` 与 `orca repo list` 中 `repo_selectors` 指向同一物理目录且存在 `repo_push_urls`。`remote_dispatch` 也接受顶层扁平别名 `remote_dispatch_script`/`remote_host`/`remote_worktree`/`remote_where`/`remote_base`/`remote_wait_timeout_s`（与嵌套对象同时设置时值须一致）；部署后可运行 `workro doctor` / `workro doctor --start-check` 校验配置与 CLI。 |
| `lanes.json` | `stages`（每项 `name`、`placement_constraint` 为 `any\|local_only\|host:<alias>`）；`lanes`（每项须含 `id`、`agent`、`placement`（如 `local`/`remote-a`/`agy_cloud`/`agy_native_cloud`/`codex_cloud`/`claude_cloud`/`cursor_cloud`/`vm_free`/`vm_pro`）、`status`（`live\|stopped\|forbidden\|entry_present_unprobed`）、`entry`、`submit_point`、`reject_codes`，可选 `account_lane`、`priority`、`key`、`probe`、`source`、`paused`、`timeout_s`、`orca_agent`） | `live`/`entry_present_unprobed` 通道须提供非空字符串 `entry`/`submit_point` 与非空唯一 `reject_codes`（可路由的 `live` 通道还须 `probe` 非空且 `reject_codes` 不含 `0`；非停用/禁用通道的 `probe` 若声明亦不得为 `null`）；`key: "direct"` 与受信任的 `key: "oauth"`（`local`/`codex_cloud`/`remote-a` 上的 `codex`）跳过网关鉴权，其余须通过 `key_allow`。**仅 `stopped`/`forbidden` 通道允许将 `entry`/`submit_point`/`reject_codes`/`probe` 设为 `null`**（`entry`/`submit_point`/`reject_codes` 键仍须保留且不可为 `""`/`[]`，`probe` 可省略或为 `null`），不会影响出机判定。任何其他不合规的 `lanes.json` 均失败关闭并报 `invalid_lanes_config`（`bin/workro-run` 在 `preflight` 阶段即于 `intake` 前停止，`workro route` 亦直接报 `invalid_lanes_config`，不再静默按 `local_only` 处理）。 |
| `routing.json` | `ratings`（`id`/`source` 仅认 `catalog/model-info.json#<model>/<effort>`、`owner line` 或 `benchmark`/`task_type` 为 `implement\|review\|diagnose`/`agent`/`family`/`group`/`model`（须在 `catalog/model-info.json` 中登记）/`effort` 为 `low\|medium\|high\|xhigh`/`priority`，可选 `launch_model`/`roles`/`tiers`/`lane_vendor`/`metered`/`work_kinds`）、`groups`、`group_members`；可选 `disabled_models`、`agent_placement_bans`、`account_windows`、`paid_accounts`、`paid_allow`、`model_family`、`tier_table` | `model` 为目录 ID（用于目录预检、`key_allow` 与评级匹配），可选 `launch_model` 为传给工作进程 CLI `--model` 的实际参数（仅允许 `group/<id>` 或 `<model>-<suffix>` / `<model>`，如 `group/example`、`example-model-high`）；`model`、`launch_model` 与 `effort` 均禁用 `auto`/`fast`/`default`/`inherit` 与 `fast` 变体，策略校验与启动只读预检拒绝目录外的已评级模型与非法 `launch_model`，详见 [operator-guide.md](operator-guide.md)。 |
| `repo-policy.json` | `version`（正整数）、`sha256`（对去掉 `sha256` 的规范 JSON 求 SHA-256，可用 `workro.policy.policy_digest` 生成）、`repos.<owner/name>`（`local_only`，可选 `repo_class`/`source`/`require_visual`/`no_self_merge`/`denied_placements`）、`legacy_policy_path`（同目录文件名，或改由 `config.json` 的 `legacy_repo_policy_path` 指定） | 两份策略取最严并集：只有 `repo-policy.json` 与所指 legacy 文件**同时**显式声明 `"local_only": false`（且 `repo_class` 为 `"normal"` 或省略）才允许非本机出机。 |
| `accept-policy.json` | `repos.<owner/name>`（`verify_commands` 非空列表，可选 `verify_groups` 分组命令列表、`repo`、`required_checks`、`high_risk_paths`），或顶层 `verify_commands` | 给 `bin/workro-run` 传 `--verify` 时，预检会自动原子写入 `repos.<owner/name>.verify_commands`；未传 `--verify` 时须已配置。配置 `verify_groups`（二维命令列表）时，`accept_remote` 会为每组分配独立临时 `HOME` 运行验收（并由 `exec_local.accept_remote_writer` 自动透传），避免跨组缓存或状态污染。 |

`workro route` 与 `workro dispatch` 还会读取同目录伴随文件：`limits.json`（**必填**，含 `freshness_s`/`local_workers`/`plane_caps`/`external_procs`/`agy_claude_5h_percent`，以及 `src/workro/dispatch.py` 读取的在途派发上限 `max_inflight_dispatches`（全局总量，默认四个平面上限之和）与 `max_inflight_dispatches_by_placement`（可选按 `placement` 分位点映射，如 `{"local": 3, "agy_cloud": 5}`，在总量之外叠加校验；映射或阈值畸形时失败关闭报 `invalid threshold in limits.json`））；`readings-map.json`（可选，缺省时账号 `group` 为 `"unknown"` 无法匹配 `routing.json`）；`config.json`（可选，`gateway_cmd`/`gateway_prefix`/`legacy_repo_policy_path`）；`keyallow-map.json`（任意活通道 `key != "direct"` 时必填，`{"lanes":{"<account_lane>":"<provider>"}}`）。`workro route` 所需的容量读数按 `src/workro/readings.py` 的顺序解析：优先环境变量 `WORKRO_CAPACITY_SCRIPT`，其次 `local-exec.json` 的 `entries.capacity_script`（绝对路径，配置畸形时报 `capacity_source_invalid`），两者均未配置时回退到网关配额快照（`config.json` 配置 `gateway_cmd`/`gateway_prefix` 时由 `gateway_snapshot.fetch_snapshot` 采集）；脚本不可执行或全部来源均不可用时分别失败关闭报 `capacity_source_not_executable` / `capacity_source_missing`。本机派单前的饱和度检查仅采集本机 worker 与外部进程数，不读取账号余量。

### 最小配置示例（全占位符，结构已用 `src/workro/` 校验）

```json
// local-exec.json
{
  "repos": { "owner/name": "/path/to/repo" },
  "repo_selectors": { "owner/name": "id:proj-1" },
  "repo_push_urls": { "owner/name": "https://github.com/owner/name.git" },
  "push_credential": {
    "host": "github.com",
    "helper": "!env HOME=/path/to/real-home gh auth git-credential"
  },
  "remote_dispatch": {
    "script": "/path/to/agy-dispatch.sh",
    "host": "host-x",
    "worktree": "id:wt-1::/path/to/remote-repo",
    "where": "cloud",
    "wait_timeout_s": 5400
  }
}
```

```json
// lanes.json（示例含 1 条本机审查通道 + 1 条非本机实现通道 + 1 条允许空字段的停用通道）
{
  "stages": [
    {"name": "build", "placement_constraint": "any"},
    {"name": "review", "placement_constraint": "any"},
    {"name": "verify", "placement_constraint": "local_only"}
  ],
  "lanes": [
    {"id": "grok-local", "agent": "grok", "account_lane": "grok", "placement": "local", "priority": 3, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "dispatch accepted", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "orca"},
    {"id": "agy-cloud", "agent": "agy", "account_lane": "agy", "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live", "entry": "/path/to/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "agy"},
    {"id": "claude-cloud", "agent": "claude", "account_lane": "claude", "placement": "claude_cloud", "priority": 0, "key": "none", "status": "stopped", "entry": null, "submit_point": null, "reject_codes": null, "probe": null}
  ]
}
```

```json
// routing.json
{
  "groups": {"Gemini Models": ["google"], "xai": ["xai"]},
  "group_members": {"Gemini Models": ["acct-a1"], "xai": ["acct-g1"]},
  "ratings": [
    {"id": "impl-agy", "source": "catalog/model-info.json#gemini-4-neon/high", "task_type": "implement", "agent": "agy", "family": "google", "group": "Gemini Models", "model": "gemini-4-neon", "effort": "high", "priority": 0},
    {"id": "rev-grok", "source": "catalog/model-info.json#grok-4.7/high", "task_type": "review", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4.7", "effort": "high", "priority": 0}
  ]
}
```

```json
// repo-policy.json（sha256 用 PYTHONPATH=src python3 -B -c "import json; from workro.policy import policy_digest; print(policy_digest(json.load(open('/path/to/workro-config/repo-policy.json'))))" 计算）
{"version": 1, "sha256": "<policy_digest>", "legacy_policy_path": "legacy-repo-policy.json", "repos": {"owner/name": {"local_only": false, "repo_class": "normal", "source": "operator"}}}
// legacy-repo-policy.json（同目录）
{"repos": {"owner/name": {"local_only": false, "repo_class": "normal"}}}
// accept-policy.json
{"repos": {"owner/name": {"repo": "owner/name", "verify_commands": ["python3 -I -B -m unittest"]}}}
// limits.json（plane_caps 必须使用 value 包装；可选在途上限支持包装或扁平形式）
{
  "freshness_s": {"value": 600, "source": "default-unsourced"},
  "local_workers": {"value": [2, 3], "source": "default-unsourced"},
  "plane_caps": {"value": {"cloud": 3, "remote": 5, "vm": 3, "local": 3}},
  "external_procs": {"value": 12, "source": "ops"},
  "max_inflight_dispatches": {"value": 8, "source": "ops"},
  "max_inflight_dispatches_by_placement": {
    "value": {"local": 3, "agy_cloud": 5},
    "source": "ops"
  }
}
```

> **在途派发上限说明（`limits.json`，以 `src/workro/dispatch.py` 为准）**：
> - `plane_caps` 必须使用 `value` 包装，且包含 `cloud`、`remote`、`vm`、`local` 四个严格正整数；`local` 必须等于 `local_workers` 硬上限。缺失或无效的平面会在路由及派发前被拒绝，错误指出对应的键。
> - `max_inflight_dispatches` 默认取四个平面上限之和；可选 `max_inflight_dispatches_by_placement` 与平面上限同名时取较小值。`remote` 还限制所有非本机派发的总数。
> - 触及总量或分位点上限时，`workro dispatch` 以退出码 `1` 零写入拒派（原因码 `workro_inflight_cap`）；`bin/workro-run` 等待并重试，最长受该节点 `--timeout`（默认 1800 秒）约束，审查拒绝后、重做写者尚未提交时的派工等待还受剩余审查协调预算约束，预算先到期时以退出码 `20` 停止并报告 `needs_human`。写者提交后，审查重做阶段另受持久写者期限约束。若节点期限先到且仍无名额，才以退出码 `1` 在 stderr 打印 `workro-run: dispatch <node> failed (rc=1): workro_inflight_cap` 及 `Next command: ...`（`--task-spec` 批量模式还会附带 `[<run_id>-<index>]` 错误行）。
> - **容量参考**：实测一台 4 核远端主机可承载 `5` 个并发写者，最初几分钟负载峰值接近核数的 `2.7` 倍（约 `2.7x`）；超出该并发规模的扩容应分流到另一个 `placement`（独立远端主机/位点），不要继续拔高单台 4 核主机的上限。详见 [operator-guide.md](operator-guide.md)。

## 3. `bin/workro-run` 参数（取自 `argparse` 定义）

| 参数 | 必填 / 默认 | 作用 |
|---|---|---|
| `--task-file` | 必填 | 非空任务说明文件路径 |
| `--repo` | 必填 | 目标仓名（`owner/name`） |
| `--allowed-file` | 必填（可重复） | 允许修改的文件路径列表 |
| `--data-level` | 必填 | `normal`、`local_only` 或 `phi`（非 `normal` 锁定本机） |
| `--title` | 必填 | 非空 PR 标题 |
| `--verify` | 可选（可重复，默认 `[]`） | 验收命令；传入时会覆盖写入 `accept-policy.json` 对应仓的 `verify_commands` |
| `--config-dir` | 可选（默认 `WORKRO_CONFIG_DIR` 或 `~/.config/workro`） | 运维配置目录 |
| `--state-dir` | 可选（默认 `WORKRO_STATE_DIR` 或 `<config_dir>/state`） | 账本与运行产物目录 |
| `--risk` | 可选（默认 `small`） | `small`、`normal` 或 `high` |
| `--run-id` | 可选（默认 `run-<UTC>-<pid>`） | 运行标识；中断续跑或重收远端结果时传原 `--run-id` 与 `--state-dir` |
| `--retry-failed` | 可选 | 以原 `--run-id` 重试已确认停止的失败节点；避开该节点此前所有失败的通道 |
| `--base-branch` | 可选（默认 `main`） | PR 基线分支 |
| `--base-sha` | 可选（默认目标仓 `HEAD^{commit}`） | 基线提交 SHA |
| `--plan-file` | 可选（默认 `--task-file`） | 计算 `plan_sha256` 的来源文件 |
| `--poll-interval` | 可选（float，默认 `10.0`） | 本机轮询 `orca worker-show` 间隔秒数 |
| `--timeout` | 可选（float，默认 `1800.0`） | 本机等待超时秒数（亦作未配 `wait_timeout_s` 时的默认预算） |

## 4. 各阶段做的事

1. **preflight**：只读校验 `local-exec.json`、`lanes.json` 与 `routing.json`（`lanes.json` 不合规报 `invalid_lanes_config`，非法或被禁 `launch_model` 报 `invalid_launch_model`，目录外已评级模型报 `rated_model_not_in_catalog`，已评级通道非 `live` 报 `rated_lane_not_live`，向 `route.preflight_lanes_config` 传入 `repo` 且 `repo-policy.json` 限制仓为 `local_only` 而仅评级非本机通道报 `repo_local_only_no_local_lane`，均在 `intake` 前失败关闭停止、不写账本与策略；各拒绝码与 `launch_model` 排障见 [operator-guide.md](operator-guide.md)）、`orca repo list` 路径一致、`repo_push_urls`、`scripts/probe_orca.py` 与 `accept-policy.json`/`--verify`。
2. **intake**（`workro intake-handover`）：校验交接 JSON 与 `item_ref` 唯一性，追加 `handover` 事件。
3. **plan**（`workro plan`）：展开 `draft_split` 并校验任务图（无环、`owned_files` 不相交、审查节点绑定写者家族等）。`intake-handover` 允许 `size` 不带 `reuses`，但 `plan` 要求 implement 节点在声明 `size` 时附带 `size.reuses`（可为空列表），且 `owned_files` 非空时须有非空 `repo`；非 normal 数据不得远端钉扎 `placement_constraint`。常见拒绝码：`missing_reuses_declaration`、`missing_repo`、`empty_graph`、`non_normal_data_on_remote_placement`。最小合法块：`"size": {"estimate_lines": 80, "reuses": ["邻近模块 wc -l 样本"]}`。通过后追加 `graph_accepted`。
4. **next**（`workro next`）：重放账本认领就绪节点，生成带 `attempt`/`fence` 租约的 `claim`。
5. **route**（`workro route`）：加载配置、实时读数与 `key_allow`，确定 `placement`/`lane`/`agent`/`model`/`effort`/`account`，追加 `route`。
6. **dispatch**（`workro dispatch --spec-file`）：核对认领、路由与 `limits.json` 在途上限（总量 `max_inflight_dispatches` 默认四个平面上限之和，叠加可选 `max_inflight_dispatches_by_placement`；超限时零写入拒派并报 `workro_inflight_cap`，映射畸形时失败关闭报 `invalid threshold in limits.json`）；本机经 `exec_local` 调 Orca，非本机经 `remote_dispatch.script` 派发并记 `submit`（提交后结果不明记 `unknown_submitted`）。
7. **collect / report**：非本机写者调 `workro collect <node>`，本机写者轮询 Orca `worker-show`/`inbox` 并调 `workro report <node> --file`。`wait` 退出码 `24` 可重收原终端；`20`（`needs_human`）和其他未证实写者已停止的失败保留写入范围，不能用 `--retry-failed` 绕过。明确停止的失败才可重试。
8. **review**：驱动自动生成绑定写者 `actual_family` 的 `<run_id>-rev` 交接并走完同套路由/派发/回收流程，产出 5 键审查裁决 JSON（`<state_dir>/verdicts/...`）。注：本机写者+本机审查、远端写者+本机审查以及非本机审查与云端分支验收路径已有 `tests/test_workro_run.py`、`tests/test_remote_review.py` 与 `tests/test_review_cloud_branch.py` 离线测试覆盖。
9. **accept**（本机写者路径）：依次运行 `workro accept <rev_id>` 与 `workro accept <impl_id>`，核验工作树 git 隔离、改动范围、异家族审查证据，并在干净检出中复跑 `verify_commands`。
10. **open-pr**：本机写者运行 `workro open-pr <impl_id> --title ... --base ...`（校验 `accept`/检查/依赖后推分支并开 PR）；非本机写者由驱动校验写者/审查回执与 5 键通过裁决（`approve`/`approved`/`pass`/`passed`/`go`/`ok`）后直接调 `gh pr create`。

## 5. 运维运行命令

```sh
# 首次运行（本机或非本机写者由 route 按配置决定；将 --data-level 设为 local_only 可强制本机）
WORKRO_CONFIG_DIR=/path/to/workro-config \
  bin/workro-run \
  --task-file /path/to/task.md \
  --repo owner/name \
  --allowed-file docs/example.md \
  --verify "python3 -I -B -m unittest" \
  --data-level normal \
  --state-dir /path/to/workro-state \
  --title "docs: 示例变更"

# 远端 collect 返回 wait 退出码 24（retryable: true）时，以原 --run-id 续跑或重收同一终端
WORKRO_CONFIG_DIR=/path/to/workro-config \
  workro --state-dir /path/to/workro-state collect <node>

# 或按 stderr 的 Next command 原样续跑 bin/workro-run（自动跳过已提交步骤直接重收同一终端并继续后续审查/开 PR）
WORKRO_CONFIG_DIR=/path/to/workro-config \
  bin/workro-run --run-id run-20261210T000000Z-1234 --state-dir /path/to/workro-state \
  --task-file /path/to/task.md --repo owner/name --allowed-file docs/example.md \
  --data-level normal --title "docs: 示例变更"
```

要放弃非运行节点，可用 `workro --state-dir <state_dir> release <node> --reason <text>`。释放会记账，不会终止进程；仍在运行、无法确认已停止、提交状态未知或已完成的节点会被拒绝。

## 6. 会话获取已部署引擎检出（`workro.engine_checkout`）

部署目录的 `release` 树会在后续部署时被切换，`bin/workro-run` 拒绝直接从 `release` 启动。会话应通过 `workro.engine_checkout` 创建或复用一个指向 `state/deploy-main/last-deployed` 的干净分离头（detached）检出（位于 `<deploy_root>/checkouts/<commit>`，绝不落在 `release` 树内），并从运维配置目录读取供应商环境文件路径与容量脚本路径，替代手工建检出、手动 `source` 与手动导出 `WORKRO_CAPACITY_SCRIPT`。

在 `$WORKRO_CONFIG_DIR/deploy.json` 中配置必要键（`capacity_script` 若省略则回退读取 `local-exec.json` 的 `entries.capacity_script`；`engine_repo` 可由调用方传 `--repo-path` 或回退读取 `local-exec.json` 的 `repos[repo]`；可选 `checkout_root` 覆盖默认 `<deploy_root>/checkouts`）：

```json
{
  "deploy_root": "/path/to/deploy",
  "engine_repo": "/path/to/workro-repo",
  "vendor_env_file": "/path/to/workro-config/dispatch.env",
  "capacity_script": "/path/to/capacity.sh"
}
```

```sh
# 从 release 树或任意目录获取/复用已校验的分离头检出（仅输出路径与提交 JSON，不打印环境文件取值）
WORKRO_CONFIG_DIR=/path/to/workro-config \
  PYTHONPATH=/path/to/deploy/release/src \
  python3 -B -m workro.engine_checkout

# 在已校验检出中加载供应商环境与容量脚本后直接启动驱动（环境文件取值仅驻留子进程内存，不输出也不入账）
WORKRO_CONFIG_DIR=/path/to/workro-config \
  PYTHONPATH=/path/to/deploy/release/src \
  python3 -B -m workro.engine_checkout --exec -- \
  bin/workro-run \
  --task-file /path/to/task.md \
  --repo owner/name \
  --allowed-file docs/example.md \
  --data-level normal \
  --state-dir /path/to/workro-state \
  --title "docs: 示例变更"
```

- 复用已有检出时会核验目录仍干净、分离头且 `HEAD` 等于 `last-deployed`；脏工作树（`engine_checkout_dirty`）、`HEAD` 偏移（`engine_checkout_head_moved`）或未分离（`engine_checkout_not_detached`）均按具名原因拒绝，绝不自动修复。
- 缺少 `vendor_env_file`（`engine_vendor_env_missing`）或缺少 `capacity_script`（`engine_capacity_script_missing`）均按具名原因拒绝；`vendor_env_file` 内的键值不会出现在标准输出、标准错误、异常文本或账本中。
