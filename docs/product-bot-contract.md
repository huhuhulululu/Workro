# 产品 bot ↔ Workro 交接契约

一页约定：产品 bot 交给 Workro 什么、Workro 回什么、谁合并、失败时产品 bot 怎么做。字段名以 `src/workro/cli.py` 的 `HANDOVER`（`intake-handover` 校验）与 `src/workro/schema.py` 的 `NODE`（路由/出机前的任务图节点）为准；未入 schema 的汇总字段标 **proposed**。

## 角色与合并权

| 方 | 职责 |
|---|---|
| 产品 bot | 构造交接 JSON、跑自己的验收检查、**合并产品仓 PR**（若同一任务并行交给两套执行链路对照，只合并其中一套开出的 PR） |
| Workro | `intake-handover` → `plan` → 调度/路由/派出 → 收取 → `open-pr`；在产品仓**只开分支和 PR，不合并** |

## 需求入口（`workro go`）

从一句话需求一路推进到开出 PR 的入口为 `workro go "<requirement>" --repo owner/name`，可选 `--risk` 取值为 `small`、`normal`（默认）或 `high`；同一轮运行用 `workro go --resume <run-id>` 续跑，`--resume` 不能与需求文本或 `--repo` 同时使用（已拆分任务仍可继续走 `bin/workro-run` 或下文交接链路）。

调用方在 Orca 会话外发起时，会交接到一个 Orca 会话并在其中继续执行；已在 Orca 会话内调用时，留在当前会话继续执行。

产品 bot 对自己的产品仓同样用需求句加 `--repo owner/name` 启动 `workro go`。该仓在本机 `repo-policy.json` 的条目必须把 `no_self_merge` 设为布尔值 `true`（文本不算），且策略判定的数据级别必须为 `local_only` 或 `normal`，否则在建立运行目录之前就拒绝。级别决定任务在哪里执行：`local_only` 仓的全部任务钉在发起运行的那台机器上；`normal` 仓的任务不钉本机，由策略与路由决定执行位置，可能在本机，也可能在远端。两种级别下，`go` 都停在已开出的 PR：不签名、不合并、不部署；最后一行 JSON 的 `prs` 列出 PR 链接。需求拆成多块时，每块各是一次独立的运行。第一块开出 PR 后，`go` 就以 `waiting` / `parts_open` 结束，报告列出每块的运行 ID、状态、PR 和正在等它的块，其余的块继续工作，但完成后不会立刻各自报告，因为它们在发起方的会话中运行，而 Orca 不接受会话发给自己的消息。产品 bot 合并所列 PR 后，在自己的会话中运行输出中的续跑命令（`next_command`）：等它的块随即在新的 main 上启动，命令继续查看，到下一个消息时结束。若不运行，后台扫描会续跑任务单，之后的报告由另一会话的扫描送达。PR 被关闭，或合并的不是记录的 head 时，等它的块不会启动，`go` 会再报告一次；以另一个 head 合并时，等它的块需要重新发单。此前按批次启动的旧运行仍以 `awaiting_bot_merge` 等待，合并这一批全部 PR 后续跑即可。

产品 bot 仍自行负责两件事：提供需求句，以及执行真机验收（这两项职责都不移交给 Workro）；同时保留上表既有的产品 bot 职责，包括跑自己的验收检查与合并产品仓 PR。

## 交接：产品 bot → Workro

入口：`workro intake-handover <file.json>`。成功回执：`{"accepted":true,"handover_id":"<item_ref>"}`。

### 顶层必填（`HANDOVER.keys`）

| 字段 | 含义 |
|---|---|
| `item_ref` | 事项稳定编号；同时作为单节点交接时的图节点 `id` |
| `repo` | 产品仓规范名 `owner/name` |
| `acceptance` | 验收标准字符串列表（≥1） |
| `risk_tier` | `small` \| `normal` \| `high` |
| `handed_at` | 事项记录中的交接时间（ISO-8601）；**不由 Workro 自填** |
| `kind` | `review` \| `implement` \| `diagnose` |
| `data_level` | `normal` \| `phi` \| `local_only` |

### 顶层可选（`HANDOVER.optional`）

| 字段 | 含义 |
|---|---|
| `source` | `implement` 用：`plan_sha256`、`approval` |
| `writer` / `writer_node` | `kind=review` 时必填 `writer_node`（且无 `draft_split`）；绑定已完成的写者节点 |
| `owned_files` / `required_checks` / `stages` / `stage` / `base_sha` | 作用域、检查、阶段、起点 SHA |
| `draft_split` | 产品 bot 提供的拆分草案（列表）；缺省由 Workro bot 起草。经 `plan` 时过调度器确定性校验 |

`draft_split[]` 每项至少 `id`、`type`；常见可选：`hard_deps`、`owned_files`、`required_checks`、`risk`、`mainline`、`graph`、`feature`、`review_of`、`base_sha`、`stages`、`stage`、`writer`、`source`、`size`、`data`（与 `HANDOVER` 内嵌 schema 一致）。

### `plan` 期图校验（`draft_split` → `validate_graph`）

`intake-handover` 只校验 `HANDOVER` schema：`size.reuses` 仍为可选键，缺省也能入库。`workro plan` 展开草案并过调度器确定性校验，下列约束在规划期才强制执行：

| 约束 | 典型 `graph_rejected` 码 | 说明 |
|---|---|---|
| 非空图 | `empty_graph` | `draft_split` 经展开后节点列表不得为空 |
| 非空 `repo` | `missing_repo` | 交接事件须带非空 `repo`；`owned_files` 非空的节点投影后亦须具备非空 `repo` |
| `size.reuses` | `missing_reuses_declaration` | `type=implement` 且 `size` 非空对象时，必须声明 `reuses` 列表（可为 `[]`） |
| 非 normal 数据 × 远端钉扎 | `non_normal_data_on_remote_placement` | 节点 `data` 示非 normal 时，不得把 `stages[].placement_constraint` 钉在远端 |

最小合法 `size` 块示例：

```json
"size": {"estimate_lines": 80, "reuses": ["src/feature/** 邻近模块样本"]}
```

### `draft_split` 节点与 `NODE`（`schema.py`）

规划后被路由的节点还应满足 `NODE`：`repo` + `data`（`repo_class`、`task_local_only`、`no_model_read`）为必填；可选含 `id`、`type`、`risk`、`writer`、`data_level`、`acceptance`、`stages` / `stage`、`size` 等。`writer` 可选键：`actual_family`、`verified`、`verified_by`、`status`。

合成样例见 [`examples/product-bot-handover.example.json`](../examples/product-bot-handover.example.json)（仅合成数据）。

## 回执：Workro → 产品 bot

产品 bot 通过 CLI 单行 JSON 轮询进度；账本事件字段见 `ledger.py` 白名单（不含任务原文）。

### 关键字段

| 字段 | 来源 | 说明 |
|---|---|---|
| `dispatchId` / `dispatch_id` | `submit.sample_ref`、派出/回报 JSON | 派出绑定 ID；账本键名为 `sample_ref` |
| `state` | `workro status` → `nodes.<id>.state` | 节点生命周期（下表） |
| `family` | `route` / `receipt` / `accept` 的 `reviews[].served_family` | 实际模型家族 |
| `pr_url` / `pr_number` | `workro open-pr` 成功载荷 | Workro 开 PR 后返回 |
| `verdict` | 审查裁决 JSON 五键：`repo`、`base`、`tip`、`diff_sha256`、`verdict` | 通过集：`approve`、`approved`、`pass`、`passed`、`go`、`ok`（`accept.py`） |

**proposed**（便于产品 bot 汇总，非单一 schema 字段）：`handover_status` ← `export` 行的 `status`（`merged` \| `unverified`）；`rework_rounds` ← `export`；`ready_notice` ← `open-pr` 成功时的摘要对象。

### `workro status` 节点 `state`

| `state` | 含义 | 产品 bot |
|---|---|---|
| `idle` | 未认领或已释放 | 等待 `next` 就绪或重交接 |
| `claimed` | 已认领未终结 | 等待派出/回执 |
| `done` | 绑定回执成功（`exit_code=0`，`status=completed`） | 走收取 → `open-pr` |
| `failed` | 绑定回执失败 | 按图重试或修订交接 |
| `rejected` | `reject` 事件（收取/审查/范围） | 修代码或缩小范围后新轮次 |
| `unknown_submitted` | 提交点已过但状态不明 | **勿重派**；等人确认工人是否仍在跑、或补报结果后再继续 |

### 交接 / 规划失败

| 阶段 | 典型 `reason` | 产品 bot |
|---|---|---|
| `intake-handover` 拒绝 | `invalid handover`、`item_ref_collision` | 修 JSON；碰撞则换新 `item_ref` |
| `plan` → `graph_rejected` | 拆分校验码（`missing_reuses_declaration`、`missing_repo`、`empty_graph`、`non_normal_data_on_remote_placement`、文件相交、缺 `writer_node`、`writer_not_in_ledger` 等） | 修 `draft_split`、补 `size.reuses`/非空 `repo`/本机钉扎，或补写者账本回执后重 `plan` |
| `route` | `routed:false` + `reason` / `excluded` | 等余量、改策略或降风险；路由拒绝且下游一次都未派出时，按「应拒单、提交数为零」验收 |

### 派出 / 收取 / 开 PR

| 阶段 | 失败信号 | 产品 bot |
|---|---|---|
| `dispatch` | `dispatched:false`、`unknown_submitted`、`before_submit_point` | 可重试仅 `failed`/`refused` 且非 `unknown_submitted`；超时/未知保持单派 |
| `accept` | `accepted:false`、`review_verdict_rejected`、`out_of_scope_change` 等 | 回修实现；审查不通过不 `open-pr` |
| `open-pr` | `missing_required_check`、`missing_accept` | 先记 `product_check` 通过事件或补依赖合并 |
| 外部合并 | `export` → `status:unverified` | 产品 bot 自行合并后，靠 `(repo, pr_number)` 合并回执变 `merged` |

## 命令流（最小闭环）

```
intake-handover → plan → (status) → next/route/dispatch → report/accept → open-pr → export
```

产品 bot 在 `open-pr` 拿到 `pr_url` 后跑自有检查；**合并由产品 bot 执行**，Workro 仅以账本 `merge` / 外部 `receipt`（`status=merged`）记录合并事实，供 `export` 汇总与外部审计对账。