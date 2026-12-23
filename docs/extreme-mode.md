# Workro 极端模式

类别：参考。读者：要判断极端模式哪几条已经能用的操作者。

极端模式把许多相互独立的任务同时铺到机外平面上执行，并且每个任务都经过跨家族审查。机外平面是 `cloud`、`remote` 与 `vm`；`local` 是本机平面。五条链路的状态以 2026-12-23 的代码为准，均已可用。

## 1. 计划检查（已有）

入口是 `src/workro/plan_check.py`，命令为 `python3 -m workro.plan_check`。

派发前它读取任务规格 JSON：

- 默认把传入的全部规格视为同一波，检查 `allowed_files` 的字面前缀是否可能重叠。`depends_on` 不能豁免重叠，因为一条 `bin/workro-run` 会同时启动该批全部分规格。
- 检查 `depends_on` 与 `hard_deps` 是否成环。

加上 `--plan` 时，`group_waves` 先按依赖分成先后波次，只在同一波内查重叠，并在结果里给出 `waves`。退出码：`0` 通过，`1` 有重叠或环，`2` 规格无法读取。

## 2. 一条命令提交多份 `--task-spec`（已有）

`bin/workro-run` 接受可重复的 `--task-spec <JSON>`。一次命令并行推进多个独立任务，且不能与 `--task-file`、`--allowed-file`、`--title`、`--verify` 混用。

`prepare_batch`（`src/workro/dispatch.py`）先校验每份规格，包括 `data_level` 与 `placement_constraint`，再拒绝文件重叠、共享资源冲突和 `hard_deps` 环。通过后，驱动用线程池同时跑完全部规格。池大小取 `limits.json` 里四个 `plane_caps` 之和（`batch_worker_cap`）。每个任务得到自己的 `run_id`，也可以自带 `data_level` 与 `placement_constraint`；省略时沿用命令行。

这一条只负责同一波同时发出。它不按 `depends_on` 排队。

## 3. 路由自动跨平面铺开（已有）

`src/workro/route.py` 已认识 `cloud`、`remote`、`vm`、`local` 四个平面。`plane_caps` 缺键或不是正整数时，`route` 失败关闭。单个节点按评级、通道是否可用、出机策略和放置约束选出一条通道。普通风险的实现节点由 `generate_review_nodes`（`src/workro/scheduler.py`）配上 `blind_cross_family` 审查；`resolve_review_exclusion` 从写者家族推导审查排除集。

一批独立任务不必逐个指定放置。同一付费层内，机外通道排在本机之前；付费层、周额度、模型档位等更靠前的条件相同时，实现节点选在途占比较低的通道，审查节点选在途占比较低的平面。同批写者逐个路由并派发，后一个能看到前一个占用的名额，因此会分散开。需要固定位置时，用 `--implement-placement` 或规格中的 `placement_constraint` 钉住。

## 4. 按依赖推进下一波（已有）

单次运行图内部已经按依赖计算就绪节点。`Scheduler.ready` 会跳过 `hard_deps` 尚未完成的节点；写者完成后，跨家族审查才进入就绪队列并可被认领。

任务之间的依赖由 `workro go` 处理（`src/workro/entry.py`）。它先发出没有依赖的任务，这一波的 PR 全部合并后，在新的 main 上自动启动依赖已满足的下一波，不必另开命令。产品仓的 PR 由产品 bot 合并，`workro go` 会以 `awaiting_bot_merge` 停下，合并后续跑同一运行即可。推进以整波为单位，不会在波内逐个补位。直接使用 `bin/workro-run` 时，`depends_on` 只供计划检查使用，整批同时启动。

## 5. 共享运行账本（已有）

`src/workro/ledger.py` 的 `Ledger` 在一个 `--state-dir` 下维护只追加的 `ledger.jsonl`。同一目录中的实现、审查、接受与合并节点把事件记进这一本账，写入时用文件锁保证单写者。同一次 `--task-spec` 批次默认共用命令上的 `--state-dir`，所以同批任务写同一本账。账本以状态目录为界，不同目录各自一本。

## 今天怎么用

1. 用计划检查确认同一波的文件互不重叠、依赖无环。
2. 用一条 `bin/workro-run`，重复传入 `--task-spec`，发出这一波独立任务。
3. 每个任务在路由选中的平面上实现，再由另一家族审查；事件写入该状态目录的账本。

任务之间有依赖时，改用 `workro go`，由它逐波启动。
