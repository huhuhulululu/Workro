# 提问：目标 2 与未放开修改的伴随测试 `tests/test_cursor_cloud.py` 存在直接冲突

## 冲突事实

目标 1、目标 2、目标 3 及 `tests/test_g1_cursor_environment.py` 验收用例已在允许写入的 4 个文件内完成，任务书给出的 6 条验收命令与其余 5 个伴随测试文件均已全部通过；但在运行伴随测试 `tests/test_cursor_cloud.py`（未在允许写入清单内，且任务书要求 `Companion tests unchanged`，同时属于 GitHub CI 必跑测试）时，`CursorCloudAdapterTests.test_cursor_dispatch_http_error_emits_and_stores_status_and_validated_code_only`（第 1715–1884 行）出现 12 处 subTest 失败：

1. **与「任意非 2xx 打印响应正文 / `error.message`」直接冲突**：
   - `tests/test_cursor_cloud.py` 直接调用 `vendor/legacy/scripts/cloud/cursor-dispatch.sh`（不带 `--environment`），明确断言任何 `error.message` 与非 JSON 原始响应正文都**不得**出现在 `proc.stderr` 或 `proc.stdout` 中。
   - 例如 `dotted_dashed_code` 子用例返回 HTTP 400 与纯文本消息 `{"error": {"code": "err.v1_2-bad", "message": "billing usage note on source.ref"}}`（不含任何密钥或 URL），测试仍显式断言 `self.assertNotIn("billing usage note", proc.stderr)`；`nested_punct_and_64_chars`、`quota_code_400`、`auth_401_with_usage_msg`、`rate_limit_429`、`non_json_url_body`、`quota_newline_valid`、`quota_newline_unmatched` 同样断言消息正文不得出现在 `stderr`。
2. **附带边界：带 userinfo 凭据的 URL 在脚本现有密钥扫描中未拦截**：
   - 上述测试多个子用例还在 `error.message` / 原始正文中放入了带用户名与密码（userinfo）的 HTTPS URL，并断言其不得出现在 `stderr`。
   - `cursor-dispatch.sh` 现有的密钥处理仅包含本机密钥原文 / Basic 编码比对与 `_C_SECRET_RE`，不含通用 URL userinfo 形态。
3. **补充说明**：
   - 响应详情行已置于原状态码行之前，因此 `src/workro/cursor_cloud.py` 对 `stderr` 末行的 `_HTTP_ERR_RES` 解析与账本落盘逻辑均未受破坏；失败仅来自 `tests/test_cursor_cloud.py` 对 `cursor-dispatch.sh` `stderr` 不得打印消息正文的旧断言。

## 请决策

请确认下一步采用哪种方案：

1. **放开 `tests/test_cursor_cloud.py` 写入权限**，更新 `test_cursor_dispatch_http_error_emits_and_stores_status_and_validated_code_only` 中对 `cursor-dispatch.sh` `stderr` 不输出消息正文的旧断言（同时仍保留账本不落消息正文与密钥脱敏断言）；并请确认是否需要在响应正文脱敏中一并把带 userinfo 的 URL 判为敏感并替换为 `[REDACTED]`。
2. **收窄目标 2 范围**（例如仅在传入 `--environment` 时打印脱敏后的响应正文，未传 `--environment` 时保持基线不打印正文），从而使 `tests/test_cursor_cloud.py` 在不改一行的前提下保持全绿。
