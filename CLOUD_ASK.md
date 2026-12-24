# 关于 Claude 云端会话状态来源（closed / idle）的确认请求

## 已完成的改动（在允许写入的文件内）
已按审查意见第 1 条完成修复并验证通过：
- `src/workro/cursor_cloud.py`：将 `_CLAUDE_ASK_ENDED_STATUSES` 收窄为 `frozenset({"closed", "idle"})`，不再将本机 CLI 监视器写入的 `"ended"`（以及 `"finished"`、`"stopped"`）视为云端会话已结束；这些状态一律按未知处理，保持席位与文件占位不释放。
- `tests/test_cloud_ask_ends.py` 与 `tests/test_s9_claude_cloud_ask.py`：从正向用例 `test_a` 移除 `"ended"`，在负向用例 `test_b` 和 `test_h` 中补充 `"ended"`、`"finished"`、`"stopped"` 保持占位的测试，并加入端到端驱动复现用例验证本机 CLI 退出写 `"ended"` 后仍维持 `writer_unconfirmed` 且阻挡共享文件的后续运行。

## 事实与任务书不符之处（对应审查意见第 2 条）
收窄为只认 `"closed"` / `"idle"` 后，核查全仓确认目前不存在真实的云端会话状态来源：
1. 仓内唯一写入 `<state_dir>/claude_sessions/<dispatch_id>.json` 的脚本 `scripts/cloud/claude-cloud-dispatch.sh` 只监视本机 `claude --cloud` 进程存活，只写 `"running"` 和 `"ended"`（本机 CLI 退出，不代表云端会话结束），从不写 `"closed"` 或 `"idle"`。
2. 仓内目前没有任何查询 Claude 云端会话状态的 CLI 子命令约定、HTTP 接口契约、凭据或配置项；同时本任务明确要求不新增配置键，且 `scripts/cloud/claude-cloud-dispatch.sh` 不在允许写入文件清单内。
3. 因此在当前仓库中，没有任何真实运行路径会产生 `"closed"` 或 `"idle"`，确认收尾通路目前仅在测试夹具写入该状态（或由仓外未知写入者更新会话文件）时才会触发。

## 请明确后续方向
1. **确认按现有会话文件契约交付**：若 `"closed"` / `"idle"` 计划由后续单独任务或仓外组件写入 `<state_dir>/claude_sessions/<dispatch_id>.json`，本单只负责消费该契约，请确认后删去本文件即可直接按当前改动收尾。
2. **补充真实会话查询来源**：若需在本单内接入真实的 Claude 云端会话状态查询，请提供具体的查询方式（CLI 命令与输出格式，或接口地址与凭据来源），并按需放开允许写入文件清单（如 `scripts/cloud/claude-cloud-dispatch.sh`）及配置键约束。
3. **调整判定口径**：若要改用其他现有可验证证据判定提问后会话已结束，请补充明确口径。
