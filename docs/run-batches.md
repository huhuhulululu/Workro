# 一次进程跑多条任务

同一个 `bin/workro-run` 进程可以重复传入 `--task-spec <JSON 文件>`，并行跑多条独立任务。重复的 `--task-spec` 与 `--task-file`、`--allowed-file`、`--title`、`--verify` 互斥。`--repo` 与 `--data-level`（`normal`、`local_only`、`phi`）仍然必填。任一条规格无法解析或字段非法时，整批在派发前拒绝，不写账本。

## 规格字段

`--task-spec` 的参数是 JSON 文件路径。`task_file` 相对该 JSON 所在目录解析。

| 字段 | 必填 | 说明 |
|---|---|---|
| `task_file` | 是 | 非空字符串。任务说明文件，相对本 JSON 的目录 |
| `allowed_files` | 是 | 非空字符串列表。该任务允许改动的路径；批次内各任务不得重叠 |
| `title` | 是 | 非空字符串。PR 标题 |
| `verify` | 否 | 非空字符串列表。给出则只作为该任务的验收命令；批量模式不写回 `accept-policy.json`。省略时，该仓须已在 `accept-policy.json` 中配置 `verify_commands` |
| `data_level` | 否 | 仅 `normal`、`local_only`、`phi`。给出则覆盖命令行 `--data-level`，用于该任务的实现与审查交接 |
| `placement_constraint` | 否 | 与下文 `--implement-placement` 同一套取值。给出则只覆盖该任务的写者钉扎 |

线程池并发取任务数与 `limits.json` 里四个 `plane_caps` 之和的较小值；没有 `plane_caps` 时用 `local_workers` 的上限。给出 `--run-id BATCH` 时，各任务的 run id 为 `BATCH-1`、`BATCH-2`（从 1 起）；省略时批次号为 `run-<纳秒时间>-<pid>`。有任务失败则进程退出码为 1。

## `--implement-placement` 钉扎写者

该旗标把这一次运行的实现节点（写者）限制在指定通道。`lanes.json` 保持不变。审查节点继续走自己的路由。合法形式：placement 名、`host:<alias>`、`lane:<id>`、单独的通道 id 或 placement 名、`<agent>@<placement>`。`local_only` 表示本机 placement，`any` 不收窄候选。单独的名字若同时匹配到不同的 placement 与通道集合，则判为歧义并拒绝。

驱动把该值传给 `workro route <节点> --placement` 与 `workro dispatch <节点> --placement`。预检找不到合法写者通道时，在 intake 之前失败且不写账本。派发时若已记下的路由不再满足同一约束，派发被拒绝，写者停留在原约束内。规格中的 `placement_constraint` 优先于命令行旗标；非法取值在派发前拒绝整批。

## 本机网关读数（未设置容量脚本）

未设置 `WORKRO_CAPACITY_SCRIPT` 时，账号余量来自 `gateway_snapshot` 返回的额度行。快照只计量网关实际返回的账号，不会为没有额度行的通道补一条健康读数。

`lanes.json` 里 `key` 为 `direct` 的通道（常见是 agy）以及快照中没有额度行的 cursor 账号因此没有读数。路由保持失败关闭，排除原因是 `account_reading_missing`。未知、过期或未带时间的额度同样不是可用容量，不会当成 `enough`。

`placement` 为 `remote-a` 的网关通道（例如 grok-remote、codex-remote）与 `lane:<id>` 钉扎走同一套判断。无约束的实现节点会把它们放进候选，当且仅当：通道为 live；`routing.json` 有该 agent 的实现评级；Orca 配置启用了该 agent；读数的 `group` 与评级一致、未过期且状态为 `enough`。`key` 不是 `direct` 时，还须有一条 `key_allow` 对该 key、账号与模型给出 `allowed: true`。缺少放行时排除原因是 `key_not_allowed`，不会当成已放行。没有 `readings-map.json` 时账号 `group` 为 `unknown`，对不上评级组，通道仍是 `account_reading_missing`。

## 共享账本与 `--state-dir`

这一进程里的全部任务共用同一个 `--state-dir`。未给出时依次使用环境变量 `WORKRO_STATE_DIR`，否则使用配置目录下的 `state`。配置目录来自 `--config-dir` 或 `WORKRO_CONFIG_DIR`，两者都未设置时为 `~/.config/workro`。驱动先做 expanduser 与 abspath，再用 realpath 得到真实路径。共享账本是 `<state-dir>/ledger.jsonl`。各任务的交接、规格与报告在 `<state-dir>/runs/<run-id>/`。账本拒绝位于 git 工作树之内的状态目录。

## 批次内按序选路

同一个批量 `bin/workro-run` 进程里的实现节点（写者）共用一把进程内锁（`_batch_route_lock`），把选路到派发的区间串行化，避免多条任务同时读到旧的在途计数而选进同一通道。

- 持有区间：写者在调用 `workro route` 前加锁，一直持有到 `workro dispatch` 返回后释放。下一条写者因此要等上一条派发返回、并在共享账本记为 `submitted` 后才会开始选路。
- 执行并发不变：派发返回并释放锁之后，等待执行与收集回执都在锁外进行，批次内各任务仍由线程池并发推进。
- 容量等待期释放：若 `route` 或 `dispatch` 因在途上限或容量不足进入退避休眠，驱动会在休眠前临时释放锁、休眠结束后再重新加锁重试，避免持锁空等而阻塞同批其他写者。
- 失败与异常释放：无论 `dispatch` 失败、返回需重选路的拒收（如 `pre_submit_failure` 或 `workro_inflight_cap`），还是选路与派发过程中抛出异常或退出，`finally` 都会释放锁；需要重选路时会在下一轮循环重新加锁。
- 不加锁的范围：审查节点（`review`）与单任务运行模式（未传入 `--task-spec`）都不获取该锁；该锁仅作用于当前单个批处理进程内，不跨进程共享。

## 示例

```sh
bin/workro-run \
  --task-spec /path/to/specs/one.json \
  --task-spec /path/to/specs/two.json \
  --repo owner/name \
  --data-level normal \
  --implement-placement lane:example-lane \
  --state-dir /path/to/workro-state
```

`/path/to/specs/one.json` 的内容如下。其中 `task_file` 解析为 `/path/to/specs/task.md`。

```json
{
  "task_file": "task.md",
  "allowed_files": ["docs/example.md"],
  "verify": ["python3 -m unittest tests.test_example"],
  "title": "docs: 示例任务",
  "data_level": "normal",
  "placement_constraint": "lane:example-lane"
}
```
