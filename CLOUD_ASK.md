# 需要确认：第 4 项与既有单测 `tests/test_workro_run_guardrails.py` 存在直接冲突（超出可写文件清单）

## 冲突事实

任务书第 4 项要求：
> 4. Environment errors during fill are labelled and stop the batch before any task starts: a missing local-exec.json or a moved checkout yields an error naming the task id, not a bare Errno and not after workers start.

但验收命令包含且不在「允许写入的文件」清单中的既有测试 `tests/test_workro_run_guardrails.py` 中，有 3 个用例（共 10 个子用例）在 **未创建 `local-exec.json`** 且 **扁平 task-spec 省略 `verify`** 的情况下调用 `bin/workro-run` 的 `main()`（仅将 `run_task` 替换为 `Mock()`），并断言进程退出码为 `0` 且 `run_task` 被调用：

- `tests/test_workro_run_guardrails.py:31,102-112`：`BatchGuardrailTests.test_batch_conflict_case_insensitive_apfs_fail_closed_and_segment_prefixes`（5 个 `kind='disjoint'` 子用例）
- `tests/test_workro_run_guardrails.py:114-128`：`BatchGuardrailTests.test_same_basename_specs_in_distinct_dirs_do_not_false_conflict`（1 个用例）
- `tests/test_workro_run_guardrails.py:31,130-144`：`BatchGuardrailTests.test_batch_pool_respects_configured_cap`（4 个子用例）

对同一输入（扁平 `--task-spec` 省略 `verify`、`--config-dir` 仅含 `limits.json` 而无 `local-exec.json`）：
- 任务书第 4 项要求：在任何 worker 启动前失败（退出码非 0、`run_task` 调用 0 次，报错带 task id）；
- `tests/test_workro_run_guardrails.py` 断言：退出码 `0`、`run_task` 被调用 N 次（同文件第 214 行已显式传 `"verify": ["true"]`，但这 3 个旧用例未传）。

因此，在不修改 `tests/test_workro_run_guardrails.py`（也不做窥探 `Mock` 的作弊判断）的前提下，无法同时满足第 4 项和验收命令全绿。

## 已完成部分

可写清单内的全部 7 项修复及回归测试均已完成并提交在本分支 `workro/s9vauto4-1-impl`：
- `bin/workro-run`（370 行，满足 `<= 380` 行预算）：已完成第 1–6 项修复（保留基线 `on_base_pinned` 改动与第 3 轮 1–5 项行为）。
- `tests/test_s9_verify_auto_fill.py`：已完成第 7 项（模块导入后恢复 `sys.path`）并新增第 1–7 项回归测试（31/31 通过）。
- 完整 18 模块验收套件实跑结果：372/382 通过，仅上述 `tests/test_workro_run_guardrails.py` 中的 10 个子用例因缺少 `local-exec.json` 触发第 4 项预检拦截而失败；`scripts/leak_scan.py` 通过。

## 请指示处理方案

请确认采用以下哪一种方案（本轮按要求未改动允许清单外的任何文件）：

1. **放行修改 `tests/test_workro_run_guardrails.py`（推荐）**：将该文件加入允许写入清单，在 `BatchGuardrailTests.run_batch`（第 31 行）与 `test_same_basename_specs_in_distinct_dirs_do_not_false_conflict`（第 121 行）的夹具规格中默认补上 `"verify": ["true"]`（与同文件第 214 行一致，不影响其测试路径冲突与并发上限的断言）。
2. **调整第 4 项范围**：明确扁平批次在 `local-exec.json` 缺失时保持放行（仅对 `local-exec.json` 损坏/缺 repo/checkout 失效或 DAG 批次在预检阶段拦截并标注 task id）。
