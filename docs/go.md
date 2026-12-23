# 用 workro go 发起并跟进一次运行

一页说明：从完整 order 到 `workro go`、journal 与续跑。环境与 `WORKRO_CONFIG_DIR` 见 [quickstart.md](quickstart.md)。

## 1. 完整 order 样例

缺任意一行 order 前缀行时，`intake_split.parse_order` 返回 `None`，split 改走拆分模型。

```text
Title: 示例任务标题
This is one task. Do not split it.
Tier: normal. Repo: owner/name.
Allowed files: docs/go.md, README.md
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_docs_cli
Size: about 40 lines including tests.

Goal: 维护 go 指南并在 README 中链入。
Acceptance: order 可被 parse_order 解析；文档中的命令与标志存在于 CLI。
```

## 2. 发起运行

状态目录默认为 `WORKRO_STATE_DIR`，未设置时为 `~/.config/workro/state`（`workro` 顶层的 `--state-dir` 可覆盖）。也可用该选项指向其它目录。

```sh
workro --state-dir ~/.config/workro/state go "$(cat order.md)" --repo owner/name --risk normal
```

`--risk` 取 `small`、`normal`（默认）或 `high`。`--repo` 须与 order 中 `Repo:` 一致。

Shell 外继续：无 `ORCA_AGENT_SESSION_ID` / `ORCA_AGENT_SESSION_SPAWN_TOKEN` 时，handoff 调用 `orca agent launch`，prompt 含 `next_command`；末行 JSON 若 `status` 为 `waiting` 且 `reason` 以 `handed_off:` 开头，会话交出后可退出 shell。已在 Orca 会话内则 handoff 记 `session_env_present` 并同进程往下执行。

运行 id：末行 JSON 的 `run` 字段；目录 `<state-dir>/entry/<run>/`（`entry.start` 在 `state_root/entry/` 下创建）。

## 3. 进度

Journal：`<state-dir>/entry/<run>/journal.json`。字段 `phase`、`status`、`reason`、`next_command`。阶段顺序：`handoff` → `split` → `drive` → `ship`（`entry.PHASE_ORDER`）。`status` 为 `done` 退出码 0，`waiting` 为 20，其余为 1。

## 4. 停下后续跑

```sh
workro --state-dir ~/.config/workro/state go --resume <run>
```

`--resume` 不可与需求文本或 `--repo` 同用。

| reason（分组） | status | 下一步 |
|---|---|---|
| `handed_off:`…、`awaiting_files`、`awaiting_signature` | waiting | 执行 JSON / journal 的 `next_command`（通常为 `go --resume <run>`） |
| `deploy_by_hand` | waiting | 执行 `next_command` 中的 deploy 命令 |
| `run_busy` | refused | 稍后重试 `go --resume <run>`（handoff 提示可间隔重试） |
| `run_lock_unavailable`、`unknown_run`、`invalid_run`、`entry_state_unavailable` | refused | 排除锁/目录问题后 `go --resume <run>` |
| `missing_repo_checkout`、`base_sha_unavailable` 及 `engine_*` checkout 原因 | refused | 修好检出/部署指针后 `go --resume <run>` |
| `plan_dir_incomplete`、`missing_pr` 及 drive 拒绝原因 | refused | `go --resume <run>` |
| `scope`、`plan_check` | refused | 修正 order 后重新 `go "$(cat order.md)" --repo …` |
| `handoff_start_unknown`、`handoff_launch_failed`、`handoff_launch_unparsed` 及 launch 错误码 | refused | `go --resume <run>` |

## 5. 人工审阅（high tier）

`--risk high` 时 ship 通过 `request_signature` 等待子 PR head 上的审阅：commit status context `88/review`（及受策略约束时的 `88/blind`）。head 由 drive 控制器在 ledger 的 `pr_opened` 中记下，不是发起人自填。取得 `88/review` 的 `success` 后，运行进入合并与部署，发起人无需手合并；`awaiting_signature` 时人/sign 后 `go --resume <run>`。