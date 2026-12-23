# 用 workro go 发起并跟进一次运行

把下面的订单保存为 `order.md`。将订单和启动命令里的 `owner/name` 换成已配置的目标仓库，并按该仓库实际情况填写文件和验收命令。

```text
Title: 在 README 中加入运行指南入口
This is one task. Do not split it.
Tier: normal. Repo: owner/name.
Allowed files: README.md
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_docs_cli
Size: about 5 lines including tests.
Goal: 在 README.md 的新读者入口中加入 docs/go.md 的链接。
Acceptance: 从该列表点击链接可打开运行指南，Verify 命令通过。
```

解析器允许省略 `Title:` 和 `Size:`，但缺少单任务声明、与命令匹配的 `Tier:` 或 `Repo:`、`Allowed files:`，或没有任何 `Verify:` 行，都会转交模型拆分。

## 启动并看进度

一次运行常超过一小时。在 Orca 会话内，或任何对命令有时限的 agent shell 里，应在后台启动并把输出写入文件；命令被杀死后运行会停住，只能续跑恢复：

```sh
nohup workro go "$(cat order.md)" --repo owner/name --risk normal > go.out 2> go.err < /dev/null &
```

发起人与运行在同一 Orca 会话时不会收到消息，应等待上述进程结束再读 `go.out`（及 `go.err`）。Orca 外可前台运行同条 `workro go`（去掉 `nohup`、重定向与 `&`）。stdout 末行是 JSON，前有报告时程序只解析末行；其中 `run` 即运行 ID。命令未返回时可在另一终端看状态目录（默认 `~/.config/workro/state`）下 `entry` 新文件夹，用 `goal.md` 核对订单：

```sh
state=${WORKRO_STATE_DIR:-"$HOME/.config/workro/state"}
ls -t "$state/entry"
run=替换为上面查到的运行ID
cat "$state/entry/$run/journal.json"
```

`journal.json` 里 `phase` 依次为 `handoff`、`split`、`drive`、`ship`，`status`/`reason`/`next_command` 说明进展，末阶段 `done` 即完成。

订单 PR 的 head 上须有 commit status：`normal` 要 `88/review` 为 `success`，`high` 还要 `88/blind` 为 `success`（以运行记录中的 PR head 为准）。在**另一** Orca 会话发起、而运行在其后会话执行的，结束（含 `refused`、`waiting`、`done`）时会收到一条唤醒消息；不在 Orca 里发起的没有消息，请看输出或 `journal.json`。

## 停下后怎么做

下表的“续跑”指在同一状态目录下执行 `workro go --resume "$run"`，只传运行 ID。若启动被拒且 `run` 为空，修复原因后重跑完整启动命令，保留原 `--repo` 和 `--risk`。

| reason | 下一步 |
| --- | --- |
| `handed_off:` 后跟会话 ID | 到该 Orca 会话看进度，它已收到续跑命令。 |
| `handoff_start_unknown`、`handoff_launch_failed`、`handoff_launch_unparsed` | 先在 Orca 核对上次启动记录。若已启动，跟进原会话。确认未启动后，在一个 Orca 会话内续跑原 ID。 |
| `run_busy`、`workro_inflight_cap` | 等持锁运行结束或派工名额释放，若本次仍停着就续跑。 |
| `awaiting_files` | 看 stderr 所列旧运行和重叠文件。若旧运行已停，按其 `resume=` 命令处理旧运行和未结 PR。冲突解除后，若当前运行已退出，再续跑当前 ID。 |
| `repo_policy_missing_entry`、`bot_repo_flag_missing`、`bot_repo_flag_false`、`bot_repo_level_not_enabled` | 与仓库维护者核对目标仓库及准入配置，确认获准后再按原参数运行。 |
| `missing_repo_checkout`、`base_sha_unavailable`、`engine_pointer_missing` | 分别恢复配置的仓库检出、远端 main 的读取或引擎部署指针。有原运行日志就续跑，否则重跑启动命令。 |
| `invalid_run`、`unknown_run`、`run_lock_unavailable`、`entry_state_unavailable` | 核对状态目录及运行 ID，恢复原日志目录的读写和加锁权限后续跑。 |
| `plan_dir_incomplete` | 从备份恢复该运行原计划中缺失的 spec 和对应的任务文本（如 `order.json` 和 `order.md`）后续跑。无法恢复时，用原订单重新启动。 |
| `scope`、`plan_check`、`data_level_policy_mismatch`、`placement_constraint_policy_mismatch` | 修正 `order.md` 后用原仓库和原风险级别重新发单。例如原单是 high，就用 `workro go "$(cat order.md)" --repo owner/name --risk high`。 |
| `missing_pr`、`missing_verdict_file`、`missing_merge` | 请控制器核对该子任务的 PR、审阅记录或合并结果，补齐对应记录后续跑。 |
| `pr_not_open`、`head_moved` | 请控制器核对原 PR 与记录的 head。可恢复为原 head 的开放 PR 时续跑，若须更换提交则重新发单审阅。 |
| `awaiting_signature`、`invalid_signature`、`rejected` | 请审阅控制器核对签名及拒审意见。原 head 获批后，若运行已退出就续跑。需要改动提交时重新发单审阅。 |
| `deploy_by_hand` | 执行 `next_command` 中针对该合并提交的部署命令。 |
| `deploy_unconfirmed` | 请部署方对照各目标的实际提交查明上次部署的结果。空回执会在续跑时再次触发此原因，由部署方根据核实的结果恢复。 |
| `deploy_refused`、`main_moved`、`release_mismatch` | 请部署方比对 main、部署指针和发布内容，按当前 main 处理失败的部署。 |

工作流仓库中发起人只需跟进 PR；high 风险等待两项签名通过后自动合并部署。`local_only`、`no_self_merge` 产品仓在 `done` / `prs_open` 时交回开放 PR，由产品 bot 验收合并。