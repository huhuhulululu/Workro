# 模型能力公开目录

> 结构化目录见 `catalog/model-info.json`。公开数值于 **2026-12-10** 逐站核验，`gpt-6.3-astra` 于 **2026-12-13** 核验，`deepseek-v4.1-flash-sg`（1214）与 `grok-4.7` Terminal-Bench 4.1 于 **2026-12-29** 核验。可路由思考档与 Workro 路由配置一致（`low` / `medium` / `high` / `xhigh`）；不含私有订阅额度、内部通道或自测胜率。
>
> **配置对齐说明**：路由示例配置（`config/routing.json`）中的模型名与思考档已与 `catalog/model-info.json` 统一（各条 `ratings[].source` 直接引用对应目录条目 `catalog/model-info.json#<model>/<effort>`），策略校验（`policy.validate_routing_catalog`）与启动只读预检（`route.preflight_lanes_config`）会以 `ratings[].model` 核对 `catalog/model-info.json` 并拒绝不在目录中的已评级模型（`rated_model_not_in_catalog`）。若底层工作进程 CLI 需要额外后缀或分组参数（如 `example-model-high`、`group/example`），请在评级中使用可选 `launch_model` 而不要改动目录 `model`；形态约束、全链路拒派规则与目录预检排障见 [operator-guide.md](operator-guide.md)。

## 一、各家族定位表

### 1. Anthropic（`anthropic`）

| 型号与思考档 | 状态 | 一句话定位 | 适合任务 | 避免任务 | 公开依据（2026-12-10） |
|---|---|---|---|---|---|
| `claude-fable-5-2` / `xhigh` | `current` | 顶格推理、复杂编排与高难审查；留给最高难度环节 | `review`, `diagnose`, `block_impl` | `bounded_fix`, `replay` | [AA](https://artificialanalysis.ai/leaderboards/models) 智能 62；[MacroscopeBench](https://macroscope.com/benchmark) 78.5（P 88.8%/R 70.4%）；[ARC-AGI-2](https://arcprize.org/leaderboard) 93.8% / [ARC-AGI-3 Standard](https://arcprize.org/leaderboard) 81.2%（页未标思考档） |
| `claude-fable-5-2` / `high` | `current` | 较低思考深度的 Fable 5.2 档位，仅由 AA 智能 62 支撑；审查与实现适配属从 `xhigh` 外推 | `review`, `diagnose`, `implement` | `bounded_fix`, `replay` | [AA](https://artificialanalysis.ai/leaderboards/models) 智能 62 |
| `claude-opus-5-5` / `xhigh` | `current` | 次选代码审查与推理档位，由 AA 58、CodeReviewBench 离线 F2 35.1 与 Vectara 9.9% 支撑；救援定位从 `max` 外推 | `review`, `block_impl`, `diagnose` | `bounded_fix`, `replay` | [AA 型号页](https://artificialanalysis.ai/models/claude-opus-5-5) 智能 58；[CodeReviewBench](https://codereviewbench.com/leaderboard) F2 35.1 / P 75.3%；[Vectara](https://github.com/vectara/hallucination-leaderboard) 幻觉率 9.9% |
| `claude-opus-5-5` / `high` | `current` | 较低思考深度 Opus 5.5 备选，仅由 AA 智能 52 支撑；审查与实现适配属外推 | `review`, `review_std`, `implement` | `bounded_fix`, `replay` | [AA 型号页](https://artificialanalysis.ai/models/claude-opus-5-5) 智能 52 |

### 2. OpenAI（`openai`）

| 型号与思考档 | 状态 | 一句话定位 | 适合任务 | 避免任务 | 公开依据 |
|---|---|---|---|---|---|
| `gpt-6.3-astra` / `xhigh` | `current` | 高难逻辑校验与高推理审计档 | `review`, `diagnose`, `block_impl` | `bounded_fix`, `replay` | 智能 62，代码审查见第三节型号级 `gaps`。[AA 型号页](https://artificialanalysis.ai/models/gpt-6-3-astra) |
| `gpt-6.3-astra` / `high` | `current` | 高思考成块实现与独立代码审查档 | `block_impl`, `implement`, `review` | `bounded_fix`, `replay` | 智能 61，代码审查见第三节型号级 `gaps`。[AA 型号页](https://artificialanalysis.ai/models/gpt-6-3-astra) |
| `gpt-6.2-sol` / `high` | `current` | 主力低误报 PR 审查门，精度与开销均衡 | `review`, `review_std`, `diagnose` | `block_impl`, `replay` | [AA 型号页](https://artificialanalysis.ai/models/gpt-6-2-sol) 智能 55；[MacroscopeBench](https://macroscope.com/benchmark) 81.7（P 91.6%/R 73.8%/信噪比 3.2） |
| `gpt-6.2-sol` / `medium` | `current` | 中等思考实现与常规审查档，由 AA 智能 52 支撑；实现与审查适配从 `high` 外推 | `implement`, `review_std`, `review` | `block_impl`, `replay` | [AA 型号页](https://artificialanalysis.ai/models/gpt-6-2-sol) 智能 52（MacroscopeBench 仅列 `high` 档） |
| `gpt-6-luna` / `medium`, `low` | `unlisted` | 无保留公开榜证据的本机有界小改写手档；适配属运维外推 | `bounded_fix` | — | 无保留公开榜数值（见 `gaps`） |
| `gpt-6.1-sol` / `medium`, `low` | `unlisted` | 无保留公开榜证据的本机有界小改写手档；适配属运维外推 | `bounded_fix` | — | 无保留公开榜数值（见 `gaps`） |
| `gpt-6.1-sol` / `high` | `deprecated` | 被 `gpt-6.2-sol` 取代的前代低误报审查型号 | `review`, `review_std` | `block_impl`, `implement` | [CodeReviewBench](https://codereviewbench.com/leaderboard) F2 37.5 / P 92.8% / R 32.6%（AA 已标废弃） |

### 3. Google（`google`）

| 型号与思考档 | 状态 | 一句话定位 | 适合任务 | 避免任务 | 公开依据（2026-12-10） |
|---|---|---|---|---|---|
| `gemini-4-neon` / `xhigh` | `current` | 主力成块实现与终端工程档，由 AA 62 与 TB 4.1 61.2% 支撑；网页交付适配属外推 | `block_impl`, `implement`, `bounded_fix` | `host_accept`, `merge` | [AA](https://artificialanalysis.ai/leaderboards/models) 智能 62；[TB 4.1](https://www.tbench.ai/) 61.2% |
| `gemini-4-neon` / `high` | `current` | 日常成块实现、有界修改与异族辅助审查 | `implement`, `block_impl`, `review_std` | `host_accept`, `merge` | [AA 型号页](https://artificialanalysis.ai/models/gemini-4-neon) 智能 60；[MacroscopeBench](https://macroscope.com/benchmark) 80.2（P 86.0%/R 75.2%） |
| `gemini-4-carbon` / `high` | `current` | 长程终端工程与多文件成块实现，由 TB 4.1 64.5%、AA 60 与 ARC-AGI-2/3 支撑 | `block_impl`, `implement`, `diagnose` | `host_accept`, `merge` | [AA](https://artificialanalysis.ai/leaderboards/models) 智能 60；[TB 4.1](https://www.tbench.ai/) 64.5%；[ARC-AGI-2](https://arcprize.org/leaderboard) 94.2% / [ARC-AGI-3 Standard](https://arcprize.org/leaderboard) 65.1%（页未标思考档） |
| `gemini-4-carbon` / `medium` | `current` | 中等思考深度 Carbon 档，由 AA 智能 58 支撑；有界修改与诊断适配从 `high` 外推 | `bounded_fix`, `diagnose`, `implement` | `host_accept`, `merge` | [AA 型号页](https://artificialanalysis.ai/models/gemini-4-carbon) 智能 58（其余榜单未拆分 `medium` 档） |

### 4. xAI（`xai`）

| 型号与思考档 | 状态 | 一句话定位 | 适合任务 | 避免任务 | 公开依据（2026-12-10 / 2026-12-29） |
|---|---|---|---|---|---|
| `grok-4.7` / `xhigh` | `current` | 排名偏低的跨家族备选（AA 35、TB 4.1 25.3%、ARC-AGI-2 61.4%、ARC-AGI-3 Standard 1.8%）；终端修复弱于 `deepseek-v4.1-flash-sg`（1214） | `diagnose`, `bounded_fix` | `block_impl`, `host_accept` | [AA](https://artificialanalysis.ai/leaderboards/models) 智能 35；[TB 4.1](https://www.tbench.ai/) 25.3%（2026-12-29）；[ARC-AGI-2](https://arcprize.org/leaderboard) 61.4% / [ARC-AGI-3 Standard](https://arcprize.org/leaderboard) 1.8%（页未标思考档） |
| `grok-4.7` / `high` | `current` | 无保留公开榜证据的降级备选；轻度诊断与有界小改属外推 | `diagnose`, `bounded_fix` | `block_impl`, `host_accept` | 无保留公开榜数值（见 `gaps`） |
| `grok-4.6` / `xhigh` | `deprecated` | 被 `grok-4.7` 取代的前代型号，仅留作 MacroscopeBench 参考 | `diagnose`, `bounded_fix` | `block_impl`, `review` | [MacroscopeBench](https://macroscope.com/benchmark) 75.9（P 83.3%/R 69.7%） |

### 5. Cursor（`cursor`）

| 型号与思考档 | 状态 | 一句话定位 | 适合任务 | 避免任务 | 公开依据（2026-12-10） |
|---|---|---|---|---|---|
| `composer-2.5` / `high` | `unlisted` | 无保留公开榜证据的窄范围机械修改备选；适配性属运维外推 | `bounded_fix`, `implement` | `review`, `diagnose` | 无保留公开榜数值（见 `gaps`） |

### 6. DeepSeek（`deepseek`）

| 型号与思考档 | 状态 | 一句话定位 | 适合任务 | 避免任务 | 公开依据（2026-12-29） |
|---|---|---|---|---|---|
| `deepseek-v4.1-flash-sg` / `high`（`1214`） | `current` | S 档有界修改与轻度诊断主力备选（TB 4.1 53.0%，显著高于 `grok-4.7` 的 25.3%）；不作 `block_impl` 与 `review` | `bounded_fix`, `diagnose` | `block_impl`, `review` | [TB 4.1](https://www.tbench.ai/) 53.0%（checkpoint `1214`，2026-12-29，对比 `grok-4.7` 25.3%） |
| `deepseek-v4.1-flash-sg` / `medium`（`1214`） | `current` | 中等思考 S 档有界修改与轻度诊断备选（checkpoint `1214`）；适配从 `high` 档外推 | `bounded_fix`, `diagnose` | `block_impl`, `review` | 无独立 `medium` 公开榜数值（见 `gaps`） |

## 二、任务类型与首选 / 备选对照表

| 任务类型 / 档位 | 首选（型号 / 思考档） | 备选（型号 / 思考档） | 公开依据与选型理由 |
|---|---|---|---|
| `block_impl`（>350 行成块实现） | `gemini-4-carbon` / `high` | `gemini-4-neon` / `xhigh` | [TB 4.1](https://www.tbench.ai/) 64.5% / 61.2%、AA 智能 60 / 62、ARC-AGI-3 Standard 65.1% |
| `implement`（一般实现） | `gemini-4-neon` / `high` | `gemini-4-carbon` / `high` | AA 智能 60 / 60、MacroscopeBench 80.2、TB 4.1 64.5% |
| `bounded_fix`（≤350 行有界修改） | `gemini-4-carbon` / `medium` | `deepseek-v4.1-flash-sg` / `high`（`1214`）→ `grok-4.7` / `xhigh` | `gemini-4-carbon/medium` AA 智能 58；`deepseek-v4.1-flash-sg/high`（`1214`，TB 4.1 53.0%）排在 `grok-4.7/xhigh`（TB 4.1 25.3%、AA 35）与 `composer-2.5/high`（无保留证据）之前 |
| `review`（高风险 / 独立审查） | `gpt-6.3-astra` / `high` | `claude-fable-5-2` / `xhigh` | `gpt-6.3-astra` 的代码审查评测见第三节型号级 `gaps`。`claude-fable-5-2` 的 MacroscopeBench 78.5（P 88.8%/R 70.4%）支持异族双审。`claude-opus-5-5` 离线 F2 35.1 / P 75.3% 作次选。 |
| `review_std`（常规标准审查） | `gpt-6.2-sol` / `high` | `gemini-4-neon` / `high` | MacroscopeBench `gpt-6.2-sol` 81.7（P 91.6%/信噪比 3.2）低噪音；`gemini-4-neon` 80.2（P 86.0%/R 75.2%）作异族备选 |
| `diagnose`（只读诊断与排障） | `gpt-6.3-astra` / `xhigh` | `claude-fable-5-2` / `xhigh` | 两者的 `xhigh` 档 AA 智能指数均为 62。`claude-fable-5-2` 的 ARC-AGI-3 Standard 型号级结果为 81.2%。 |
| `host_accept` / `merge` / `replay` | 确定性命令 / 宿主验证 | — | 依赖机器验收与回放脚本，不按前沿模型能力榜分派 |

## 三、暂无公开证据或未覆盖的维度清单

1. **仅存在于脚本渲染图表的榜单已移出 `evidence`**：Artificial Analysis Coding Agent Index、AA-Omniscience 指数与子项及 `composer-2.5` 的 CAI v2 / Terminal-Bench v2 均仅存于前端脚本图表中，未在静态公开页面文本列出，已全部移入对应条目的 `gaps`。`grok-4.7/high`、`composer-2.5/high`、`deepseek-v4.1-flash-sg/medium`（`1214`）与 `gpt-6-luna` / `gpt-6.1-sol` 的 `low` / `medium` 档当前无保留公开榜数值。
2. **DesignArena 迁移与失配**：`designarena.ai` 已重定向至 `intelligence.ai`，主榜不再展示 Elo，移动端榜单数值与旧录不符且未拆分思考档，`data-viz` 路径跳至 Website HTML 榜无数据可视化排名，原全部 Elo 已移入 `gaps`。
3. **ARC-AGI 思考档与评测列说明**。历史条目在 `gaps` 中注明榜单的思考档缺口，并记录 ARC-AGI-3 的 **Standard** 列和 Provider adapter 列的区别。[ARC-AGI 榜单](https://arcprize.org/leaderboard)
4. **CodeReviewBench 实盘榜与思考档缺口**。`gpt-6.3-astra` 的离线 harness 榜单行只给出型号级结果，分数记在目录 `gpt-6.3-astra/high` 条目的 `gaps` 中。前端通过 `/api/live.json` 加载的实盘采纳率（`applied`）同样是型号级指标。[CodeReviewBench 榜单](https://codereviewbench.com/leaderboard)
5. **Vectara 单档与 METR 停更**：[Vectara](https://github.com/vectara/hallucination-leaderboard) 仅录单档 `claude-opus-5-5`（9.9%，仅记于 `xhigh`）；[METR Time Horizon v1.1](https://metr.org/time-horizons/) 已停更，未覆盖现役型号。

## 四、厂商发布新模型时的更新流程

当任一厂商发布新模型时，按以下顺序逐站查阅公开榜单并更新 `catalog/model-info.json` 与本文档（须记录最终具体页 URL，不存重定向旧址或纯站点根，除非榜单本身发布于该页）：

1. **Artificial Analysis**（[Models 总榜](https://artificialanalysis.ai/leaderboards/models)及各型号详情页 `https://artificialanalysis.ai/models/<slug>`；脚本图表页 [Coding Agents](https://artificialanalysis.ai/agents/coding-agents)、[Omniscience](https://artificialanalysis.ai/evaluations/omniscience) 仅在公开页面直接可见文本数值时才入库）。
2. **Terminal-Bench 4.1**（[www.tbench.ai](https://www.tbench.ai/)）：核对真实终端环境解决率与明确思考档。
3. **MacroscopeBench**（[macroscope.com/benchmark](https://macroscope.com/benchmark)）：核对代码审查综合分、精确率、召回率与信噪比。
4. **CodeReviewBench**（[codereviewbench.com/leaderboard](https://codereviewbench.com/leaderboard)）：核对离线 harness 的 F2、精确率与召回率。
5. **ARC-AGI**（[arcprize.org/leaderboard](https://arcprize.org/leaderboard)）：核对 ARC-AGI-2 与 ARC-AGI-3 **Standard** 列，每型号仅记一条并注明页未标思考档。
6. **Intelligence（原 DesignArena）**（[intelligence.ai/leaderboard](https://intelligence.ai/leaderboard)）：仅在最终具体页直接展示明确思考档的对应指标时才入库。
7. **Vectara**（[GitHub](https://github.com/vectara/hallucination-leaderboard)）：核对封闭文档摘要幻觉率，单档型号不得跨思考档重复引用。

**保留范围规则**：每个厂商只追踪**最新与次新**两代模型。新代上线并有公开数据时，上一代降为 `deprecated`，更早世代移出目录；主流榜单未收录但运维仍可路由的型号标 `unlisted`。凡页面未列出、仅存在于脚本图表或未拆分思考档的指标，一律记入 `gaps` 并写明原因，不编造分数或排名，同步更新 `checked` 日期并跑通 `tests/test_model_info.py`。

## 五、能力信息与本地测量政策

- **能力来源**：模型能力判断只取权威公开榜单与公开评测，定期整理并标注最终公开链接与查阅日期；属于路由取舍或跨档外推的判断只写在定位与 `gaps` 说明中，不混入公开证据。
- **禁止自建能力评测**：本项目不自建模型能力基准测试，不用自跑题库给模型打分，也不在目录或账本中记录「本地实测成功率 / 通过率」等能力评分字段。
- **本地测量边界**：仅允许测量公开榜单不可能给出的三类运行事实——① 订阅或通道实际如何扣减用量；② 在本项目自身 shell 与运行时下的真实耗时与超时表现；③ 路由请求的模型 ID 在链路上是否被静默替换。
