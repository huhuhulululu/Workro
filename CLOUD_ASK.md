# F9 与允许写入清单外既有用例 `tests/test_s9_deploy_root.py` 存在输出断言冲突

首轮提交 `d3a24afd11dad3e785dd95937b332190f8c1d877` 已原样 cherry-pick，且 F1–F15（含 F9）已全部在允许写入清单内完成修复并提交于分支 `workro/s358c1r2-1-impl`（提交 `2f75ca8`）；全部 8 条验收命令与 5 组伴随测试模块均已全绿，且 `scripts/leak_scan.py` 通过。

但按任务书规则发现一处需要修改允许写入清单外文件才能让全套测试通过的冲突：

## 冲突证据

- **F9 要求**：`scripts/deploy-main.sh` 在成功路径上不得丢弃门禁校验器输出，需同时在成功与拒绝时显示每个 PR 的 tier/reason 以及规则关闭提示行，不作其他输出改动。
- **既有测试断言（不在允许写入清单内）**：`tests/test_s9_deploy_root.py` 的以下两处断言要求 `scripts/deploy-main.sh` 成功时 `stdout` 仅包含 `drift=0` 与 `deploy-main: apply/drift rc=0`，且 `stderr` 为空：
  1. `DeployRootScriptTests.test_p6_deploy_output_permissions_and_failures`（`tests/test_s9_deploy_root.py:193-194`）：
     - `self.assertEqual(result.stdout, f"{drift}deploy-main: apply rc=0\n{drift}deploy-main: drift rc=0\n")`
     - `self.assertEqual(result.stderr, "")`
  2. `DeployRootScriptTests.test_deploy_replaces_pointer_that_became_unreadable_after_gate`（`tests/test_s9_deploy_root.py:229-230`）：
     - `self.assertEqual(result.stdout, f"{drift}deploy-main: apply rc=0\n{drift}deploy-main: drift rc=0\n")`
     - `self.assertEqual(result.stderr, "")`
  3. 此外 `test_unavailable_pointer_backup_preserves_deploy_result`（`tests/test_s9_deploy_root.py:247`）同样断言 `gate.deploy().stderr == ""`。
- **实测结果**：
  - 在 `d3a24afd`（未改 `scripts/deploy-main.sh`）上运行 `PYTHONPATH=src nice -n 15 python3 -B -m unittest tests.test_s9_deploy_root`：18/18 通过。
  - 在当前实现 F9 后的提交（`2f75ca8`）上运行同一命令：上述 2 个用例失败，因为 `result.stdout` 前置输出了门禁校验器打印的 3 行（`deploy-gate: trusted-signers absent...`、`deploy-gate: high-tier-paths absent...`、`deploy-gate: PR #7 tier=normal reason=default`）；若改打印到 `stderr` 亦会触发上述 3 处 `stderr == ""` 断言失败。
- **阻断原因**：`tests/test_s9_deploy_root.py` 不在本次任务的「允许写入的文件」清单中，因此未触碰该文件；但托管合并门禁会运行全量 `tests/`，不更新该测试将无法通过全量测试。

## 请确认处理方式

1. （推荐）将 `tests/test_s9_deploy_root.py` 加入下一轮允许写入清单，同步更新该两处 `stdout` 断言以包含 F9 新增的门禁输出行（保留现有 `2f75ca8` 的 F1–F15 修复）；或
2. 若希望保持 `tests/test_s9_deploy_root.py` 原断言不动，请明确调整 F9 的输出要求。
