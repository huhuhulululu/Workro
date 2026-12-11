# 跨运行共享索引设计说明（Cross-Run Index）
Status: Rejected design, not for implementation.

## 1. 背景与问题

当前运维常为每次 `bin/workro-run` 传入独立 `--state-dir`（`bin/workro-run:228`），各 run 仅读写本目录 `<state_dir>/ledger.jsonl`（`src/workro/ledger.py:374`）。结果是并发或先后运行之间彼此失明：无法看到兄弟 run 的已核实提交与合并，无法跨 run 汇总指标，也无法让 `limits.json` 的在途上限跨进程生效。

## 2. 方案对比与选型：(a) 共享账本 vs (b) 并列只追加索引

| 维度 | (a) 共享 `ledger.jsonl` + `run_id` 标签 | (b) 并列只追加索引（如 `<state_root>/index.jsonl`） |
|---|---|---|
| 阶段 1 改动面 | 大：需改 `bin/workro-run:282`（`WORKRO_NEXT_NODE`）、补 `cli.py:672-915` 跨进程锁、拆分 `exec_local.py:2349`/`remote_dispatch.py:360`/`cursor_cloud.py:134` 跨 I/O 持锁，并处理 `bin/workro-run:14,233,360` 并发写 `accept-policy.json` | **最小**：阶段 1 仅新增只追加投影与重建模块及窄写钩子；不改 `scheduler`/`cli`/`accept`，不接入任何门控 |
| 锁争用 | 3 个派发器持 `ledger.exclusive_lock()` 跨子进程/网络 I/O，并发 run 互卡 | `index.jsonl.lock` 仅包短读写（毫秒级），**永不跨子进程或网络持锁** |
| 隐私边界 | **结构性不满足**：`ledger.jsonl` 须存 `worktree_path`（`ledger.py:160`）、`report_path`（`:159`）、`acceptance`（`:130`）、`graph` JSON（`cli.py:722`）与 `reason`（`:147`） | **构造即脱敏**：白名单投影结构化元数据，schema 彻底剔除路径与自由文本 |
| 损坏半径 | 单行损坏（`ledger.py:445`）阻断全部 run 的全部命令 | 各 run 账本彼此隔离；**但索引本身损坏对所有未来读取该索引的门控均为全局失败关闭**（需 `rebuild` 或关闭 opt-in） |
| 迁移与双写 | 合并旧账本易撞 `node_id`/`fence`（`cli.py:415`、`scheduler.py:1494`）并破坏相对 `report_path` | 存量目录原地不动；需按 §5 锁序与去重键处理双写及重建 |

**结论：选择 (b) 并列只追加索引，并拆分为「阶段 1 最小只写投影」与「后续门控/能力启用（§6）」。**

## 3. 阶段 1 最小方案（Opt-In 影子投影，不参与任何门控）

- **严格 Opt-In 与确定回滚**：仅当显式传入 `--index-path` 或设置非空 `WORKRO_INDEX_PATH` 时启用索引；两者皆未设置时，驱动与 CLI **完全不读写索引**，只使用本 run 账本（不做任何隐式默认路径探测）。回滚即取消环境变量/参数，确定退回单 run 账本。
- **仅投影已存在的账本事件**（`src/workro/ledger.py:13-35` `EVENT_TYPES`）：
  - 核心 5 类：`submit`（`:21`）、`receipt`（`:22`）、`unknown_submitted`（`:23`）、`pr_opened`（`:27`）、`merge`（`:30`）。
  - 复用既有释放事件：`worker_release`（`:33`，已由 `exec_local.record_worker_report` 在 `exec_local.py:3345-3368` 落账，阶段 1 一并投影供后续上限回放复用）。
  - 阶段 1 **不新增** `claim/write_ahead` 预占、不接入门控读路径、不改 `cli.py`/`accept.py`。
- **复用的 `_FIELD_SCHEMAS` 白名单字段**（`src/workro/ledger.py:102-103,115-163`）：
  - 标识与路由：`type`（`:116`）、`node`（`:117`）、`repo`（`:120`）、`node_type`（`:121`）、`attempt`（`:134`）、`fence`（`:135`）、`timestamp`（`:136`）、`placement`（`:123`）、`lane`（`:155`，`exec_local._base_ledger_event` `:2026` 仅写 `placement=dispatch.lane`，投影层规范化为 `placement="local"` + `lane`）、`agent`（`:124`）、`model`（`:125`）、`launch_model`（`:126`）、`effort`（`:127`）、`family`（`:129`）、`risk`（`:122`）。
  - 交付与结果：`branch`（`:156`，见 `remote_dispatch.py:394`、`cursor_cloud.py:171`、`automerge.py:59`）、`sha`（`:143`）、`commit`（`:142`，见 `remote_dispatch.py:447`、`cursor_cloud.py:213`、`automerge.py:61`）、`pr_number`（`:141`，见 `accept.py:4058`、`automerge.py:62`）、`status`（`:148`）、`state`（`:146`）、`exit_code`（`:139`）。
  - 数值 `usage`（`ledger.py:102-103,162`）：仅投影 `input_tokens`/`output_tokens`/`cost_usd`/`duration_s`；因 `usage.source` 在 `ledger.py:103` 为自由 `"str"`（`exec_local._build_usage` `:1992-1997`、`remote_dispatch._parse_wait_usage` `:83-93` 原样抄入），阶段 1 **省略 `usage.source`**（若后续保留，仅允许闭集 `{"executor","worker_report","review_script","non_repo","remote_script","unavailable"}`，集外拒绝写入）。
  - 唯一新增字段：`run_id`（复用 `ledger.py:101,234-238` `"handle"` 校验，取自 `bin/workro-run:243` 或迁移目录名）。`account`/`sample_ref` 不进阶段 1。

## 4. 隐私与信任边界

- **零路径、零自由文本、零凭据**：索引 schema 彻底不包含 `worktree_path`、`report_path`、`state_dir`、`acceptance`、`graph` JSON、`excluded`、`review_plan`、`reason`、`account`、`sample_ref`、URL、主机名与邮箱。所有字符串写入前过 `ledger._SENSITIVE_PATTERNS`（`ledger.py:56-98`）、`_CONTROL_CHAR_RE`（`:100`）与 `export._ABS_PATH_RE`（`export.py:24-29`）；`repo`/`branch`/`sha`/`launch_model` 走既有严格校验（`ledger.py:323`）；权限 `0o600`，且用 `ledger._is_inside_git_work_tree`（`:329-347`）禁止落在 git 工作树内。
- **跨 run 信任边**：共享索引**只能由本机驱动进程写入**；索引路径与 `WORKRO_INDEX_PATH` **严禁透传进任何工作进程环境**（`exec_local._scrubbed_worker_env`、远端派发脚本环境及提示词均剥离），防止不受信任的工作进程借追加假记录影响后续驱动决策。

## 5. 并发锁、崩溃/半写与迁移重建

- **复用锁原语**：写路径复用 `Ledger.exclusive_lock`（`ledger.py:376-406`：`RLock` + `flock LOCK_EX` 锁 `index.jsonl.lock`）；只读路径复用 `export._ReadOnlyLedger` + `_open_regular_readonly`（`export.py:150-198`：`O_RDONLY|O_NOFOLLOW|O_NONBLOCK` + `S_ISREG` + `LOCK_SH`）；原子替换复用 `exec_local._atomic_write_bytes`（`exec_local.py:1640-1659`）。
- **防死锁锁序**：`index.jsonl.lock` 永不跨子进程、`git`/`gh` 或网络持锁。双写时加锁顺序固定为 `<run>/ledger.jsonl.lock` → `index.jsonl.lock`，禁止反向。`workro index rebuild --root <state_root> --index-path <path>` 必须分两步：**先**逐个以 `_ReadOnlyLedger` 扫描 `<state_root>/*/ledger.jsonl` 并**释放全部单 run 账本锁**，**再**独占 `index.jsonl.lock` 执行原子 `os.replace`——**严禁在持有 `index.jsonl.lock` 期间调用 `_ReadOnlyLedger`**（否则与持账本锁跨 I/O 的 `exec_local.execute_local` / `remote_dispatch.execute_remote` 形成 AB-BA 死锁）。
- **崩溃、半写与幂等迁移**：每行纯 ASCII 紧凑 JSON，单次 `write+flush+os.fsync`（`ledger.py:421-429`）；`SIGKILL` 由内核自动释锁。追加前检非空文件末尾为 `\n`，遇到无换行残行或坏 JSON 一律**失败关闭**返回 `index_unreadable`——注意这是对所有后续索引消费方的**全局失败关闭**（各 run 账本本身仍完好隔离，但共享视图与依赖它的未来派发门控会一起停，直到执行 `rebuild` 或取消 opt-in）。通过去重键 `(run_id, node, type, attempt, fence, status)` 保证 `rebuild` 幂等、存量目录零迁移成本。

## 6. 后续阶段（Later — Not Stage 1）与必须继承的不变式

以下能力均不在阶段 1 实现，但设计规则在此冻结，供后续 PR 继承：

1. **真实按通道在途上限（`limits.json` `max_inflight_dispatches_by_lane`）**：
   - **单派发单槽不变式**：在途槽按 `(run_id, node, attempt)` 唯一计 **1**，同键后继事件**替换**前序状态（若引入预占则为 `write_ahead` → `submit` → `unknown_submitted`，绝不按事件种类相加，对齐 `exec_local._count_ledger_submitted_unsettled` `exec_local.py:1236-1280` 与 `dispatch._resolve_inflight_entries` `dispatch.py:445-458`）。
   - **`worker_release` 语义**：仅 `status in ("released", "stopped_and_released")` 释放槽位；`release_failed` 必须**保留占槽**（与 `exec_local.record_worker_report` `:3326-3368` 紧随其后写 `unknown_submitted` 的意图一致）。
   - **代码收拢与后续接线**：将 `exec_local._count_ledger_submitted_unsettled` 与 `dispatch._resolve_inflight_entries`（含 `TODO(PR #31)` `:481-482,508-509`）收拢到统一回放；在 `dispatch._parse_placement_inflight_caps`（`dispatch.py:270-307`）同构加入 `max_inflight_dispatches_by_lane` 并决定是否淘汰 `max_inflight_dispatches_by_placement`；另做 `cli.py` 向 `route`（`route._local_capacity_ok`/`route.route`）注入按通道在途数、`bin/workro-run:45` 补 `workro_inflight_cap` 退避；`bin/workro-run:14,286` 的 `_submit_lock` 包住同进程 `route`+`dispatch` 两段，仅在跨进程替代该串行语义后才可删除。
2. **原生通道 exit 24 引用解释（搁置 PR #110）**：
   - **仅核实提交可解释不变式**：只有本机驱动已通过 `ls-remote`/fetch 核对并落账的 `receipt.commit`（已完成推送）或 `merge.commit`（`status="merged", exit_code=0`）才允许解释引用变更；**严禁用派发 stdout 写入的未核实 `submit.branch`（`remote_dispatch.py:385-394`）单独放行任何引用**。
   - **独立后续改动**：为 `remote_dispatch._ls_remote_commit`（`:95-105`）复用 `cursor_cloud._remote_git_opts`（`cursor_cloud.py:20-25,115-119`）透传私仓 `push_credential`；拆分 `remote_dispatch._wait_failure_reason`（`:278-288`）输出闭集逐引用原因码。
3. **跨 run 统计与交付字段补齐**：
   - 共享索引直接支持独立的跨 run 按 `repo`/`lane`/`placement`/`model`/`family` 吞吐、重试次数、数值 `usage` 与 `pr_opened`/`merge` 汇总；注意它**不能替代**依赖 `handover`/`graph`/`handover-splits/` 计算交接至合并时延及新 review 节点（`bin/workro-run:333`）返工的 `export.export`（`export.py:444-584`），若未来扩展 `export.py` 跨 run 需另增不含自由文本的 `handover` 关联键。
   - 后续按需改动：`bin/workro-run:171-177,357-358`（`remote_open_pr`）补记 `pr_opened`、`accept.py:4056-4059` `pr_opened` 补 `branch`，以及若审计聚合需要再评估是否引入 `account`/`sample_ref`。

## 7. 测试计划

1. **阶段 1 Opt-In 与影子写测试**：未设 `WORKRO_INDEX_PATH`/`--index-path` 时零读写索引文件；开启后验证 5 类核心事件 + `worker_release` 投影落盘，且不阻断任何门控；取消环境变量即完全回退。
2. **隐私与环境隔离负样本**：注入含绝对路径、`report_path`、自由文本 `reason`、非常规 `usage.source`、密钥形状的事件，断言投影拒绝或剥离；验证工作进程子环境不含 `WORKRO_INDEX_PATH`。
3. **半写全局失败关闭与无死锁重建**：尾部注入无换行残行断言返回 `index_unreadable`；并发持单 run 账本锁时跑 `rebuild` 断言不发生 AB-BA 死锁，且连跑两次字节级幂等。
4. **后续门控回归（阶段 2+）**：验证同 `(run_id, node, attempt)` 的 `write_ahead`→`submit`→`unknown_submitted` 只计 1 槽、`release_failed` 不释放槽位；验证 exit 24 仅放行已核实 `receipt`/`merge` 提交、拒绝仅凭未核实 `submit.branch` 放行。

## 8. 待拍板开放问题

1. **孤儿预占清理（后续上限阶段）**：若后续引入 `write_ahead` 预占，进程 `SIGKILL` 残留记录是强制人工 `worker_release` 还是允许 `rebuild` 核对无 `submit` 后清理？
2. **索引轮转与保留期**：长期运行后 `index.jsonl` 的归档策略（如按月归档已结算行，仅保留活跃槽位与近 N 天已核实提交）。
3. **`by_placement` 兼容周期**：后续上线 `max_inflight_dispatches_by_lane` 时，`max_inflight_dispatches_by_placement` 是保留一版叠加还是直接替换？
4. **跨 run `export.py` 优先级**：是否需要为 `export.export` 补充不含自由文本的 `handover` 关联键，还是仅保留独立跨 run 指标汇总即可？

## Review findings

本设计历经两轮评审均获 REJECT，不再进入第三轮修订，结论保留作后续方案参考。

### Round 1（分支 `origin/cursor/rv-d119`，3 HIGH / 6 MEDIUM / 1 LOW）

- **HIGH 1（修订已修）**：同派发的 `write_ahead`/`submit`/`unknown_submitted` 按事件类相加会造成单派发占两槽，且引用 `write_ahead_entry:` 与禁写 `reason` 冲突。
- **HIGH 2（修订已修）**：默认路径回退导致清空 `WORKRO_INDEX_PATH` 无法退回单 run 账本；修订版改为严格 opt-in。
- **HIGH 3（修订已修；第 2 轮续查出 `receipt.commit` 缺口）**：未核实的 `submit.branch` 不得放行 exit 24，且需明确仅本机驱动可写、索引路径不得进入工作进程环境。
- **MEDIUM 4（修订已修）**：`worker_release` 已由本地执行器落账，仅 `released`/`stopped_and_released` 放槽，`release_failed` 必须保槽。
- **MEDIUM 5（修订已修）**：`usage.source` 是自由字符串而非闭集枚举，直接投影违反零自由文本；修订版阶段 1 省略该字段。
- **MEDIUM 6（修订已修）**：索引损坏触发的 `index_unreadable` 对依赖它的未来门控是全局失败关闭，只隔离单 run 账本而非派发。
- **MEDIUM 7（修订已修；第 2 轮续查出 `cli.py` 矛盾）**：初稿超出最小改动范围且「零改动 `cli.py`/`accept.py`」前后矛盾；修订版拆分后续阶段并移除 `account`/`sample_ref`。
- **MEDIUM 8（修订已修）**：索引缺少 `handover`/`graph`/`handover-splits/`，无法替代 `export.export` 的交接至合并时延与新 review 节点返工统计。
- **MEDIUM 9（修订已修，但引出第 2 轮 HIGH 1）**：持 `index.jsonl.lock` 时调用 `_ReadOnlyLedger` 会与持账本锁跨 I/O 的派发器形成 AB-BA 死锁。
- **LOW 10（修订部分缓解；第 2 轮复现）**：行号引用相对 `origin/main` 漂移。

### Round 2（分支 `origin/cursor/rv-d119b`，1 HIGH / 5 MEDIUM / 3 LOW，均未修订）

- **HIGH 1**：并发 `rebuild` 扫完账本并释放锁后再 `os.replace` 替换 `index.jsonl`，扫描与替换之间新追加的 `submit` 会被旧快照静默覆盖且不再重发，也不会触发 `index_unreadable`。
- **MEDIUM 1**：`run_id` 未存入现有账本，活写用驱动 `run_id` 而重建用目录名，且单 `state_dir` 可含多 run，导致同一派发拆成两套去重键。
- **MEDIUM 2**：声称阶段 1 不改 `cli.py`，却依赖注册 `workro index rebuild` 子命令作为恢复路径，前后矛盾。
- **MEDIUM 3**：`ledger.py:323` 仅校验 `launch_model`，并未对 `repo`/`branch`/`sha` 做格式校验。
- **MEDIUM 4**：两套既有在途计数彼此不一致且均不按 `(node, attempt)` 替换，不能称「对齐」；此外远端与 `cursor_cloud` 终态只写 `receipt` 不写 `worker_release`，仅按 `worker_release` 放槽会漏放。
- **MEDIUM 5**：远端收集在 stdout 已含 SHA 时直接写 `receipt.commit` 而不调 `_ls_remote_commit`，索引未区分核实来源，不能把 `receipt.commit` 当成驱动已核实证明。
- **LOW 1**：同进程多线程各自新建锁实例时 `flock` 不互斥，且末尾换行检查须与 `write+flush+fsync` 同处一把进程内唯一排他锁内。
- **LOW 2**：将本地事件 `placement` 规范为 `"local"` 时未排除已带独立 `placement` 与 `lane` 的远端/`cursor_cloud` 事件。
- **LOW 3**：行号仍落后 `origin/main`，且 `origin/main` 已在单账本路径实现 `route.route` 的 `inflight_by_lane` 与 `count_inflight_dispatches_by_lane` 注入，后续应表述为替换数据源。
