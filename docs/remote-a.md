# remote-a 经 Orca 的落点

`placement` 必须是精确字符串 `remote-a`。`agent` 为 `codex` 或 `grok` 时，`remote_dispatch.execute_remote` 调用 `_execute_orca_remote`，由 `orca_remote` 组装无 shell 的 Orca 受监督 worker 参数。同落点的 `agy` 仍走 `agy-dispatch.sh`。`route.remote_dispatch_exclusion` 对其他代理返回 `remote_a_requires_agy`；`codex`/`grok` 在 `orca` 块未启用、未列入 `agents` 或校验失败时返回 `remote_a_orca_unconfigured`。

## local-exec.json 的 orca 块

`load_orca_remote_config` 只读 `WORKRO_CONFIG_DIR/local-exec.json` 的顶层对象 `orca`。允许的键是 `enabled`、`command`、`environment`、`repo_selector`、`repo_selectors`、`agents`、`worker_identity`、`poll_interval_s`、`timeouts`、`base`。未知键失败关闭。下列值为占位符。

```json
{
  "enabled": true,
  "command": "orca",
  "environment": "example-env",
  "repo_selectors": {"owner/example-repo": "id:proj-example"},
  "agents": ["codex", "grok"],
  "worker_identity": {"name": "Example Worker", "email": "<mailbox>"},
  "poll_interval_s": 15
}
```

- `enabled`：布尔值。省略按 `false`。加载路径要求显式 `true`，否则 `remote_a_orca_unconfigured`。非布尔值为 `invalid_orca_enabled`。
- `command`：CLI 名（如 `orca`）或绝对可执行路径。禁止空白、`..`、相对路径，以及 shell 与 Python 一类启动器。启用后做可执行检查时，找不到可执行文件则 `orca_command_not_executable`。
- `environment`：传给 `worker-start --on`、`worker-show --environment` 与 `worker-release --environment`。禁止 `local`、空白和敏感形状。
- `repo_selectors`：仓键（如 `owner/example-repo`）到选择器。选择器为 `id:<project-id>` 或 `name:<name>`。先按仓键查找，缺项回退单个 `repo_selector`。两者都空则 `missing_orca_repo_selector`。
- `agents`：非空且无重复，元素只能是 `codex` 与 `grok`。
- `worker_identity`：恰好含 `name` 与 `email`。只写入任务 spec 的提交身份页脚，不进入 argv，也不写入账本。上面的邮箱位置只保留占位符。
- `poll_interval_s`：`worker-show` 间隔秒数，须为正的有限数且不超过 3600。省略为 15。可选 `timeouts` 的 `collect_s` 默认 5400，是整次回收的截止时间；`submit_s`、`poll_s`、`release_s` 默认 120、30、30。

## 派发

`_execute_orca_remote` 在写 spec 前拒绝这些情况：数据级别受限（`data_level_local_only`）、缺仓或基线、仓策略不允许出站（`repo_policy_local_only`）、实现节点缺少 `owned_files`，以及同一 attempt 已有终态失败（`orca_submit_unknown`，该 attempt 不再提交）。非返工把基线钉在引擎记录的 40 位 `base_sha`；节点或 `orca.base` 若是另一枚 SHA，则 `base_mismatch`。返工使用与 `base_sha` 一致的已记录 SHA，不一致则 `rework_base_moved`。两类基线都在隔离裸仓核对远端规则摘要。

分支在提交前定死。attempt 为 1 时是 `workro/<task_id>`，否则是 `workro/<task_id>-attempt-<n>`。`compose_worker_spec` 在正文后追加页脚：作者与提交者使用 `worker_identity`，只推送 `refs/heads/` 下这一支，并要求收尾写出 `pushed_sha`。正文还带合成样本声明、可写文件、时间盒，以及验收环境说明：临时目录若在符号链接下，使用前用 `os.path.realpath` 解析为真实路径。

启动参数为：`command orchestration worker-start --on <environment> --worktree new-child --repo <selector> --agent <agent> [--model <model>] --task-title workro:<task_id>:<node_id>:a<attempt> --spec-file <绝对路径> --json`。每次启动子进程前，最后一道门重读数据级别、`orca` 的启用状态、环境名、agents、命令与仓选择器，再比对仓策略快照。只有退出码 0 且 JSON 给出合法 `dispatchId`（`ctx_` 后接 1 至 64 位小写字母或数字）才记 `submit`。该事件的 `branch` 为上述分支，`reason` 为 `orca_env:<environment>;attempt_task=<0|1>`（attempt 大于 1 时为 1）。超时、信号，或不能证明发生在提交前的失败，把该 attempt 记为终态 `orca_submit_unknown` 并释放槽位。

## 写者分支的回收

`collect_remote` 按该次 `submit` 的 `placement`、`agent` 与 `reason` 选后端。`reason` 以 `orca_env:` 开头时走 Orca 回收，不调用 Agy 的 `wait`。当前 `environment` 必须与记录一致，否则 `orca_environment_changed`。绑定按 `orca_env:<environment>;attempt_task=<0|1>` 解析。没有分号时，前缀后的整段就是环境名，且尝试标记为假，所以旧写法 `orca_env:<name>:attempt_task` 不会被读成 `<name>`。环境名匹配后，标记为 1 时按 `_cloud_task` 取分支：attempt 为 1 是 `workro/<task_id>`，否则是 `workro/<task_id>-attempt-<n>`。标记为假时分支一律是 `workro/<task_id>`。不符则 `invalid_remote_branch`，不写账本。

回收在同一截止时间内轮询 `worker-show --json`，返回的 `dispatchId` 必须等于记录的句柄。下列情况继续按 `poll_interval_s` 轮询：`running`；`stage` 为 `server_record`；`waitingOnHuman` 已给出且不是布尔值（省略或 null 按 false，不因此续查）；`succeeded` 且 `waitingOnHuman` 为真。`state` 为 `failed`、`cancelled` 或 `abandoned` 且 `waitingOnHuman` 为真时，回收不退出、不写 `backpressure`，而在截止时间内继续按 `poll_interval_s` 轮询；若到截止仍是这一矛盾，记 `unknown_submitted`（`collect_timeout`），不释放 worker。只有状态不是 `succeeded` 且不是这三种终态、同时 `waitingOnHuman` 为真时，才写可再次回收的 `backpressure`（`waiting_on_human`），不释放 worker。这三种终态且 `waitingOnHuman` 为 false、省略或 null 时，写失败回执后调用 `worker-release`。

只有 `state` 为 `succeeded` 且不再等待人工时，才对 `repo_push_urls` 执行 `git ls-remote`，查询 `refs/heads/<分支>`。查询用的临时目录先经 `os.path.realpath` 变成真实路径。输出必须恰好一行：规范化 SHA 加上该 ref。成功回执为 `status=completed`、`reason=pushed`，`commit` 取这一 SHA，然后 `worker-release`。回收不读取报告中的 `pushed_sha`。`workro report` 在 `orca` 已启用时返回 `remote_collect_required`，未启用时返回 `remote_a_orca_unconfigured`。`ls-remote` 暂时失败写 `backpressure`（`collect_ls_remote_failed`）且不释放；没有 SHA 或输出畸形则记 `unknown_submitted` 且不释放。到达截止时间记 `collect_timeout`，同样不释放。
