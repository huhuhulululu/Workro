# 外部移动端验收适配器（mobile_autosana）

`src/workro/mobile_autosana.py` 是面向非 PHI 仓库的公开、fail-closed 适配器，用于调用外部移动端验收脚本 `autosana-run.sh`（该脚本不在本仓库内）。

## 前置安全检查（全部在启动子进程前完成）

以下任一条件不满足时，适配器直接拒绝执行并返回 `MobileAcceptResult(passed=False, refused=True, exit_code=None)`，不会启动任何子进程：

1. **仓库策略（`repo_policy`）**：
   - 必须为映射对象；
   - `local_only` 必须严格为 `False`；
   - `data_level` 不能为受限级别（仅白名单允许 `normal` 或 `public`；若包含 `repo_class`，也必须为 `normal`）；
   - `allow_mobile_autosana` 必须严格为 `True`（显式开启）。
2. **执行参数**：`timeout_s` 必须为有限正数且不超过上限（默认 300 秒，上限 3600 秒），`runner_args` 必须为不含空字节的字符串序列。
3. **运行脚本路径（`runner_path` 或 `WORKRO_AUTOSANA_RUNNER`）**：
   - 优先使用显式 `runner_path`，未提供时读取 `WORKRO_AUTOSANA_RUNNER`；
   - 相对路径会在校验前相对调用方当前工作目录解析为绝对路径再传入子进程，避免受 `cwd` 或 `PATH` 劫持而执行未校验文件；
   - 必须存在、为普通可执行文件，不得为符号链接，且不得全局可写（world-writable）。
4. **API 密钥文件（`api_key_path`）**：
   - 仅通过 `os.stat(..., follow_symlinks=False)` 检查文件存在、为普通文件（非符号链接）且权限严格为 `0600`；
   - 适配器绝不打开、读取或记录密钥文件内容。

## 执行契约与结果映射

适配器以参数列表形式调用外部脚本，固定 `shell=False`，并在独立进程组内施加有限超时（超时后终止进程组并返回 `reason="runner_timeout"`、`timed_out=True`）。

脚本需在最后一个非空标准输出行（按 `\n`/`\r\n` 分行，保留字符串内合法 JSON Unicode 字符，不对末行中途截断）打印单个 JSON 摘要对象（如 `verdict`、`passed`、`failed`、`error`、`actions`、`run_status`）。仅当退出码为 `0` 且摘要满足 `verdict == "pass"`、`failed == 0`、`error == 0` 时返回 `passed=True`；**任何非零退出码均绝不视为通过**。

| 场景 / 退出码 | `passed` | `reason` |
| --- | --- | --- |
| `0` 且摘要通过 | `True` | `pass` |
| `0` 且摘要缺失/非法 JSON | `False` | `invalid_summary_json` |
| `0` 且摘要未满足通过条件 | `False` | `verdict_mismatch` |
| `1` | `False` | `flow_failed` |
| `2` | `False` | `wait_timeout` |
| `3` | `False` | `api_or_pending_error` |
| `4` | `False` | `config_or_arg_error` |
| `5` | `False` | `pre_upload_check_failed` |
| `6` | `False` | `local_lock_held` |
| `7` | `False` | `pending_run_unterminated` |
| 其他未知退出码 | `False` | `unknown_exit_code` |
| 子进程超时 | `False` | `runner_timeout` |

## 摘要脱敏与持久化

- 返回的 `MobileAcceptResult` 为不可变（frozen）dataclass，摘要中所有 `http://` 与 `https://` URL（含嵌套结构与键名）都会被替换为 `[REDACTED_URL]`。
- `MobileAcceptResult` 构造及 `serialize_result` / `persist_result` 也会拒绝任何残留的 `http://` / `https://` URL，且持久化拒绝写入符号链接目标。
- 代码、文档与测试均不含私有路径、主机名、域名、应用包名或凭据。
