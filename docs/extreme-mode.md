# Workro 极端模式

类别：参考。读者：要判断极端模式哪几条已经能用的操作者。

极端模式把许多相互独立的任务同时铺到机外平面上执行，并且每个任务都经过跨家族审查。机外平面是 `cloud`、`remote` 与 `vm`；`local` 是本机平面。五条链路的状态以 2026-12-23 的代码为准，均已可用。

## 1. 计划检查（已有）

入口是 `src/workro/plan_check.py`，命令为 `python3 -m workro.plan_check`。

派发前它读取任务规格 JSON：

- 默认把传入的全部规格视为同一波，检查 `allowed_files` 的字面前缀是否可能重叠，`depends_on` 不能豁免重叠。
- 检查 `depends_on` 与 `hard_deps` 是否成环。

加上 `--plan` 时，有先后依赖（含间接依赖）的规格可以重叠，其余规格即使分属不同波次也不能重叠，结果里另给出 `waves`。`bin/workro-run` 对声明了依赖的批次也按这条规则检查。退出码：`0` 通过，`1` 有重叠或环，`2` 规格无法读取。

## 2. 一条命令提交多份 `--task-spec`（已有）

`bin/workro-run` 接受可重复的 `--task-spec <JSON>`。一次命令推进多份任务规格，同波任务可并行执行，声明的依赖会约束后继启动；且不能与 `--task-file`、`--allowed-file`、`--title`、`--verify` 混用。

依赖清单先由 `plan_check.prepare_dependency_batch` 校验文件重叠、共享资源冲突、缺失依赖和依赖环。通过后，驱动用线程池并行执行已就绪的规格，并按依赖启动后继。池大小取 `limits.json` 里四个 `plane_caps` 之和（`batch_worker_cap`）。每个任务得到自己的 `run_id`，也可以自带 `data_level` 与 `placement_constraint`；省略时沿用命令行。

## 3. 路由自动跨平面铺开（已有）

`src/workro/route.py` 已认识 `cloud`、`remote`、`vm`、`local` 四个平面。`plane_caps` 缺键或不是正整数时，`route` 失败关闭。单个节点按评级、通道是否可用、出机策略和放置约束选出一条通道。普通风险的实现节点由 `generate_review_nodes`（`src/workro/scheduler.py`）配上 `blind_cross_family` 审查；`resolve_review_exclusion` 从写者家族推导审查排除集。

一批任务不必逐个指定放置。同一付费层内，适用时先将符合小修偏好的 `bounded_fix` 候选排在不符合该偏好的候选前，再按机外优先于本机排序；没有适用的小修偏好时直接按机外优先排序。其他前序条件相同时，实现节点按通道在途占比选择，审查节点按平面在途占比选择；后续写者能读到先前派发后的占用量，因而可分散到负载较低的候选。需要固定位置时，用 `--implement-placement` 或规格中的 `placement_constraint` 钉住。

## 4. 按依赖推进下一波（已有）

单次运行图内部已经按依赖计算就绪节点。`Scheduler.ready` 会跳过 `hard_deps` 尚未完成的节点；写者完成后，跨家族审查才进入就绪队列并可被认领。

任务之间的依赖由 `workro go` 处理（`src/workro/entry.py`）。拆成多块的任务单，每块各是一次独立的运行（`src/workro/entry_parts.py`）。没有依赖的块立即启动，其余的块在自己的前置都合并进 main 后立即启动，不等无关的块。做完的块先上线，失败的块只挡住依赖它的块。产品仓的 PR 由产品 bot 合并，`workro go` 会以 `parts_open` 停下并列出 PR，合并后由后台扫描续跑，等它的块随即启动。此前按波次启动的旧运行仍整波推进。直接使用 `bin/workro-run` 时，批处理调度器会按 `depends_on` 启动就绪任务，前置成功后可在无关任务仍运行时启动后继，前置失败则跳过其后继。

## 5. 共享运行账本（已有）

`src/workro/ledger.py` 的 `Ledger` 在一个 `--state-dir` 下维护只追加的 `ledger.jsonl`。同一目录中的实现、审查、接受与合并节点把事件记进这一本账，写入时用文件锁保证单写者。同一次 `--task-spec` 批次默认共用命令上的 `--state-dir`，所以同批任务写同一本账。账本以状态目录为界，不同目录各自一本。

## 今天怎么用

1. 用计划检查确认同一波的文件互不重叠、依赖无环。
2. 用一条 `bin/workro-run`，重复传入 `--task-spec`，发出这一波独立任务。
3. 每个任务在路由选中的平面上实现，再由另一家族审查；事件写入该状态目录的账本。

任务之间有依赖时，可在规格中声明 `depends_on`，仍由一条 `bin/workro-run` 按依赖启动；要等前置合并进 main 后再启动后继，用 `workro go`。
