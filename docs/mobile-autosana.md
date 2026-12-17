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
| `0` 且摘要缺失/非法 JSON/非法 UTF-8/非有限数值 | `False` | `invalid_summary_json` |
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

- 末行以严格 UTF-8 解码（不使用 `errors="replace"`）；末行含非法 UTF-8 字节（例如字符串内的 `0xff`）时摘要视为不可解析，结果为结构化失败，绝不判为通过。
- 摘要解析通过 `parse_constant` 与浮点钩子拒绝 `NaN`、`Infinity`、`-Infinity` 以及溢出为无穷的数值（如 `1e309`、`1e400`），此类输出视为不可解析，绝不判为通过。
- 返回的 `MobileAcceptResult` 为不可变（frozen）dataclass。URL 脱敏采用**整值替换**：任何字符串值（递归覆盖嵌套映射的键名与列表元素），在移除空白与控制/格式字符后若不区分大小写地包含 `http:` 或 `https:`，整个值都会被替换为 `[REDACTED_URL]`（覆盖带方括号的 IPv6 主机、含括号的路径、`http:/host`、`http:` 加反斜杠等形式）；重名键以 `#2`、`#3` 后缀区分。`urls_stripped` 记录被替换的值数量。
- `MobileAcceptResult` 构造会拒绝任何残留 URL 或非有限数值；`serialize_result` 输出仅含 ASCII 的 JSON，`serialize_result` / `persist_result` 对适配器返回的任何结果均不会抛出异常，且持久化拒绝写入符号链接目标。
- 代码、文档与测试均不含私有路径、主机名、域名、应用包名或凭据。
