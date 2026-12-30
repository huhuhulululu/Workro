# 用 workro go 发起并跟进一次运行

把下面的订单保存为 `order.md`。将订单和启动命令里的 `owner/name` 换成已配置的目标仓库，并按该仓库实际情况填写文件和验收命令。

```text
Title: 在 README 中加入运行指南入口
Tier: normal. Repo: owner/name.
Allowed files: README.md
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_docs_cli
Size: about 5 lines including tests.
Goal: 在 README.md 的新读者入口中加入 docs/go.md 的链接。
Acceptance: 从该列表点击链接可打开运行指南，Verify 命令通过。
```

完整订单需包含与命令匹配的 `Tier:` 和 `Repo:`、`Allowed files:` 及至少一行 `Verify:`，`Title:` 和 `Size:` 可省略。
交单前先把每一条 Verify 命令在当前 main 上各跑一遍，除了这张订单本身要改的（一项新测试，或一处要修的故障）之外，它在那里必须是绿的。若它在 main 上是红的，是因为 Allowed files 以外的文件，就先另开一张订单修好 main，或把命令收窄到这张订单的文件，否则这次运行会白跑三轮写手，然后被拒绝。
对于 `normal`（默认）或 `high` 的完整订单，若 `Size:` 估计不超过 100 行，或除 `tests/` 下的测试和以 `.md` 结尾的文档外最多只允许改一个文件（通配模式按多个文件计），引擎校验通过后直接生成一个任务，其他情况（包括 `small`）交给模型拆分。

## 启动并看进度

一次运行可能持续一小时或更久。在 Orca 会话内，或在命令有时限的 agent shell 中，用下面的命令在后台启动，把输出写入文件。命令若被终止，就要续跑才能继续。
```sh
nohup workro go "$(cat order.md)" --repo owner/name --risk normal > go.out 2> go.err < /dev/null &
```

在同一 Orca 会话发起并执行时，发起人收不到消息，等后台进程结束再读 `go.out`。若由另一 Orca 会话执行，运行结束时会向发起会话发一条唤醒消息，包括因 `refused` 或 `waiting` 停下时。
在 Orca 会话外发起时，命令会提前返回，末行的 `status` 为 `waiting`，`reason` 以 `handed_off:` 开头。这一行不是运行结果。此时没有消息，结果看 `journal.json`。若 shell 没有命令时限，也可前台执行 `workro go "$(cat order.md)" --repo owner/name --risk normal`。

标准输出的最后一行是 JSON 结果，前面可能有报告。程序只解析末行，其中的 `run` 就是运行 ID。进程尚未结束时，可在另一终端列出状态目录下 `entry` 中的新文件夹，文件夹名就是运行 ID，可用其中的 `goal.md` 核对订单。
```sh
state=${WORKRO_STATE_DIR:-"$HOME/.config/workro/state"}
ls -t "$state/entry"
run=替换为上面查到的运行ID
cat "$state/entry/$run/journal.json"
```

`journal.json` 里 `phase` 依次为 `handoff`、`split`、`drive`、`ship`，`status`/`reason`/`next_command` 说明进展，末阶段 `done` 即完成。

`done` 不一定表示已经上线。运行以 `done` 结束时，消息标题、报告首行和末行 JSON 的 `outcome` 会写明结果，是下面三种文字之一：

- `live`：全部 PR 已合并，并已在配置的主机上线。
- `handed in, NOT merged: the bot of this repository must check and merge the open pull requests`：只交回了 PR，至少有一个在运行结束时没有合并记录，接下来由该仓库的 bot 检查并合并。
- `merged, not deployed by this run`：全部 PR 已合并，但本次运行没有把它们全部部署上线。

这段文字是运行结束时记录的状态，之后续跑已结束的运行只会重复它，不会重新读取 PR。

在自动合并的工作流仓库中，每次运行只把下一个已签名的 PR 放入本机队列。上线前和等锁重试时，若同仓库还有其他可用的 PR，就按入队顺序合成一批（共 2 到 4 个），否则立即单独上线。
合批的头提交仍需同时取得 `88/review` 和 `88/blind` 签名。若查明本次 PR 未随批次合并，运行会输出原因并改为单独上线。

## 拆成多块的任务单

拆分结果多于一块时，每块各是一次独立的运行，有自己的运行 ID、文件夹和日志，自己完成拆分之后的各阶段，包括上线和部署。原任务单的运行只负责查看和启动：每 15 秒看一遍各块，某块的全部前置都已合并进 main，就立即启动这一块，不等其他块。做完的块先上线，失败的块只挡住依赖它的块。
任务单 `journal.json` 的 `parts` 列出每块的名字和运行 ID，各块日志的 `parent` 是任务单的运行 ID，各块的输出在自己文件夹的 `resume.log` 中。任务单自己的 `children` 和 `merges` 一直为空，末行 JSON 的 `prs` 汇总所有块的 PR。

全部块都是 `done` 时，任务单以 `done` / `parts_done` 结束。有一块需要处理，或没有块在工作也没有块能启动时，命令以 `waiting` / `parts_open` 结束。报告逐块列出运行 ID、状态、PR 和正在等它的块。同一块的同一原因只为此结束一次命令，其余的块继续工作。命令仍在运行时，各块的结果由任务单统一报告。其他块还在工作时，扫描可能先单独报告一次已上线的块，任务单的报告会再次列出它。
某块等文件或签名一直没等到时，命令也会为此结束一次，该块写作 `still waiting`，扫描会让它继续等。

命令结束后才做完或停下的块，结果不会立刻送到发起方：这些块在发起方的会话中运行，而 Orca 不接受会话发给自己的消息。发起方处理完报告所列的事项后，应在自己的会话中运行 `next_command`。它不会重新启动正在工作或已做完的块，只继续查看，到下一个消息时结束。若没有人运行它，稍后由另一会话的扫描送达报告。

看到 `parts_open` 后：

- 某块失败时，按该块的 `reason` 在下表找到处理办法，再续跑这一块，或续跑任务单。手动续跑任务单会把每个已停下又没做完的块各启动一次，做完的块不会重跑。
- 停在 `deploy_by_hand` 的块虽已合并，但不算做完，依赖它的块不会启动。
- 产品仓的块停在开放的 PR 时，由产品 bot 合并报告中列出的 PR。合并后，下一次扫描会续跑任务单，等它的块随即启动，不必手动续跑。PR 被关闭，或合并的不是记录的 head 时，任务单会再报告一次，等它的块不启动。
- PR 以另一个 head 合并后，续跑也不会启动等它的块，这些块需要重新发单。
- 某块因检查停下（`checks_timeout`、`checks_failed`、`checks_no_machine`），而它的 PR 之后被合并时，须手动续跑一次该块或任务单，等它的块才会启动。
- 后台扫描只在有块可以启动、全部块已完成，或所等 PR 的状态有变化时，才续跑停在 `parts_open` 的任务单。扫描不会通过任务单重跑失败的块。

对任务单执行 `go --stop`，会同时停住它的所有块，并列出各块仍在工作的写入节点。任务单和每个已启动的块各留下一个停止文件，即状态目录的 `entry` 下各运行文件夹中的 `stop`。要继续，须先把它们全部删除。拆分后只有一块的任务单，以及在此之前按波次启动的旧运行，仍按原来的方式继续。

## `repo-policy.json` 里单个仓库条目

下面只列 `repos` 下每个 `owner/name` 对象可写的键（不含文件顶层的 `version`、`sha256` 等）。生效策略是 `repo-policy.json` 与同目录 legacy 策略文件按最严并集合并后的结果。

| 键 | 必填 | 对发单者的含义 |
| --- | --- | --- |
| `local_only` | 是 | 布尔值。仅当本文件与 legacy 里该仓条目都显式为 `false`，且该仓未出现在 legacy 文件顶层的 `local_only` 名单（字符串数组）里，且两侧条目都满足出机白名单（见 `repo_class`、`source`，以及可选键合法）时，该仓才可能按 `normal` 数据级别使用非本机通道；否则按 `local_only` 处理，任务只能在本机执行。 |
| `repo_class` | 否 | 字符串。若填写，必须是 `"normal"` 才参与“允许出机”判定；为 `phi`（大小写不敏感）时该仓按 phi 数据级别处理，拒绝一切模型调用。省略则只看其它字段。 |
| `source` | 否 | 字符串，标注策略来源。值为 `phi`（大小写不敏感）时与 `repo_class` 为 phi 同等对待。 |
| `no_self_merge` | 否 | 布尔值。产品仓若希望 `workro go` 在 PR 检查就绪后交回开放 PR、由产品 bot 真机验收并合并，须设为 `true`；缺省或为 `false` 会在建立运行前以 `bot_repo_flag_missing` / `bot_repo_flag_false` 拒绝（工作流仓库本身不走此判定）。 |
| `require_visual` | 否 | 布尔值。为 `true` 时，验收提交开 PR 前必须把 `visual` 检查记为通过；否则会因 `missing_required_check` 拒绝开 PR，订单会停在这一步。 |
| `denied_placements` | 否 | 非空字符串数组，元素须为 `remote-a`、`agy_cloud`、`agy_native_cloud`、`claude_cloud`、`cursor_cloud`、`codex_cloud`、`vm_pro`、`vm_free` 之一且不重复，最多 16 项；与 legacy 同仓条目取并集后写入合并策略。合法时路由不会把任务派到所列执行平面（本机 `local` 不在此列）。任一侧列表非法时，该仓会被当作 `local_only`，任务只能在本机执行（策略仍能正常加载合并）。 |

## 停下后怎么做

Workro 会在后台扫描中断的运行并续跑，启动命令不等扫描结束。新运行或手动续跑报出运行 ID 时、进入 `ship` 阶段时、结束并释放运行锁后，都会触发扫描。自动续跑只在以 `done` 结束后触发扫描。拆开的任务单在查看各块时，若有已停下但仍会被自动续跑的块，约每五分钟触发一次扫描。没有 Orca 会话或本机还没有登记过运行时不会自动扫描。
也可以单独执行 `workro go --sweep`，不需要 `--repo`，手动扫描不删分支。每次扫描都覆盖所有仓库，包括已登记的运行、与它们同在一个 `entry` 文件夹的运行，以及默认状态目录下的运行。同一时间只有一次扫描，已有扫描时命令输出空结果并以 0 退出，一次扫描最多 120 秒。后台自动扫描在给出结果后，每次最多清理工作流仓库中一个已完成且 PR 全部合并的运行，跳过已叫停的运行及其子任务。扫描只删除仍指向账本所记提交、且该提交在已合并的 PR 或运行目录中另有留存的远端写手分支和评审分支，仍被开放 PR 使用的分支留待以后再查。
`workro go --sweep --check` 无需 Orca 会话，只列出现在要续跑的运行、要发的提示和要补发的报告，不加锁、不续跑、不发消息、不写文件。有事可做时以 0 退出，没有时以 3 退出。提示或报告发送失败或没有得到应答时，至少等 300 秒才会再次尝试。没有应答的消息可能已经送达，所以同一内容在没有应答的情况下最多发送三次，之后视为已告知，不再补发，也不再列出。发送失败不受三次限制。

只有启动时记有 `auto_resume: true`、日志和账本超过两分钟未更新且两次检查都无人持锁的运行才会续跑，包括等文件或签名，以及因运行、合并或主机繁忙、PR 暂时无法核实而停下的运行，还有部署时没有得到主机的有效答复（`host_unconfirmed`）或读不到 main（`main_unconfirmed`）而中断的运行。引擎仍会自己续跑的运行，bot 不要重新发单。没有进展时最多自动重试五次，每次重试后依次等 60、300、1500、1800 和 1800 秒，第五次等满后仍无进展就算卡住并提示发起会话。等待文件或签名另计。
`drive` 阶段原因含 `all_lanes_failed` 或 `split` 阶段原因为 `no_decompose_route` 时，最多自动重试 50 次。前三次重试后分别等 60、300 和 1500 秒，从第四次起每次重试后都等 1800 秒，第 50 次之后也一样。有进展时连续无进展的次数清零。第 50 次之后再过 1800 秒仍无进展，就算卡住并提示发起会话。首次自动重试后超过 24 小时仍未恢复，也算卡住。

启动结果不明、日志或账本损坏、PR 已变更或部署需要人工处理时，Workro 会提示发起会话。用 `workro --state-dir "$state" go --stop "$run"` 可在日志旁留下 `stop` 文件，禁止自动续跑。命令列出仍在工作的写入节点，现有进程继续运行，但本波写手尚未启动的运行，会在等文件期间下一次查看时以 `stop_requested` 结束，不再派出写手。写手已启动、由 Workro 自己合并的运行，会在合并前以 `stop_requested` 结束，等签名、排队或跑合并检查时也一样，PR 保持打开；合并检查期间收到的停止，要等检查结束才生效。若停止命令在合并请求发出后才到，合并会照常完成：手动启动或手动续跑的运行接着部署，自动续跑的运行和任务单的块则在部署前停下。之后仍可手动续跑。自动续跑的输出在运行目录的 `resume.log` 中。

下表的“续跑”指在同一状态目录下执行 `workro go --resume "$run"`，只传运行 ID。若启动被拒且 `run` 为空，修复原因后重跑完整启动命令，保留原 `--repo` 和 `--risk`。

| reason | 下一步 |
| --- | --- |
| `handed_off:` 后跟会话 ID | 到该 Orca 会话看进度，它已收到续跑命令。 |
| `handoff_start_unknown`、`handoff_launch_failed`、`handoff_launch_unparsed` | 先在 Orca 核对上次启动记录。若已启动，跟进原会话。确认未启动后，在一个 Orca 会话内续跑原 ID。 |
| `pool_cap_reached` | 拆分工人一直没等到空的本机席位。有席位空出后续跑。 |
| `run_busy`、`workro_inflight_cap` | 等持锁运行结束或派工名额释放，若本次仍停着就续跑。 |
| `awaiting_files` | 看 stderr 所列旧运行和重叠文件。若旧运行已停，按其 `resume=` 命令处理旧运行和未结 PR。冲突解除后，若当前运行已退出，再续跑当前 ID。 |
| `repo_policy_missing_entry`、`bot_repo_flag_missing`、`bot_repo_flag_false`、`bot_repo_level_not_enabled` | 与仓库维护者核对目标仓库及准入配置，确认获准后再按原参数运行。 |
| `missing_repo_checkout`、`base_sha_unavailable`、`engine_pointer_missing` | 分别恢复配置的仓库检出、远端 main 的读取或引擎部署指针。有原运行日志就续跑，否则重跑启动命令。 |
| `engine_deploy_root_unset` | 没有可用的引擎部署根目录。在 `WORKRO_DEPLOY_ROOT` 或 `deploy.json` 的 `deploy_root` 中设好后续跑，`run` 为空则重跑启动命令。 |
| `invalid_run`、`unknown_run`、`run_lock_unavailable`、`entry_state_unavailable` | 核对状态目录及运行 ID，恢复原日志目录的读写和加锁权限后续跑。 |
| `plan_dir_incomplete` | 从备份恢复该运行原计划中缺失的 spec 和对应的任务文本（如 `order.json` 和 `order.md`）后续跑。无法恢复时，用原订单重新启动。 |
| `no_decompose_route` | 没有通道能承接拆分工人。按 stderr 所列原因恢复通道后续跑。 |
| `invalid_plan_reply` | 拆分工人的回复不是有效的计划 JSON。续跑，会重新派一个拆分工人。 |
| `deferred_unstartable` | 剩余任务的依赖都无法满足，续跑也不会变。为尚未合并的任务改正依赖后重新发单。 |
| `scope`、`plan_check`、`data_level_policy_mismatch`、`placement_constraint_policy_mismatch` | 修正 `order.md` 后用原仓库和原风险级别重新发单。例如原单是 high，就用 `workro go "$(cat order.md)" --repo owner/name --risk high`。 |
| `missing_pr`、`missing_verdict_file`、`missing_merge` | 请控制器核对该子任务的 PR、审阅记录或合并结果，补齐对应记录后续跑。 |
| `base_missing_merge` | 按波次启动的旧运行：未能确认新读到的 main 含有上一波的合并提交，下一波没有启动。核对远端 main 含有这些提交后续跑。 |
| `parts_open` | 拆开的任务单有块需要处理。报告列出了每块的运行 ID、状态和 PR。续跑失败的块或任务单。产品仓请合并所列 PR，等它的块随后自动启动。处理完后运行 `next_command` 继续查看。 |
| `stop_requested` | 该运行或它所属的任务单有 `stop` 文件。确认要继续后，删除 `stop` 文件再续跑。拆开的任务单须删除它和各块的全部 `stop` 文件。 |
| `awaiting_bot_merge` | 按波次启动的旧运行：产品仓这一波的 PR 还没全部合并，后面有依赖它们的任务。产品 bot 合并全部 PR 后续跑。 |
| `pr_not_open`、`head_moved` | 请控制器核对原 PR 与记录的 head。可恢复为原 head 的开放 PR 时续跑，若须更换提交则重新发单审阅。 |
| `checks_failed:` 后跟检查名列表 | 该 PR head 上仍有未通过的检查。修复或等待检查变绿后续跑同一运行 ID。 |
| `checks_timeout` | 检查在时限内一直是 pending。变绿后续跑。 |
| `checks_no_machine:` 后跟检查名列表 | GitHub 未分到机器导致检查被取消。重新启动或等待该检查后，续跑同一运行 ID。 |
| `checks_unverified` | 在时限内未能核实 PR 或其检查状态。确认能读取该 PR 及其检查后，用同一运行 ID 续跑。 |
| `awaiting_signature`、`invalid_signature`、`rejected` | 请审阅控制器核对签名及拒审意见。原 head 获批后，若运行已退出就续跑。需要改动提交时重新发单审阅。 |
| `ship_refused`，后面可能跟 `:` 和一段文字 | 合并步骤拒绝了该 PR，这段文字是原因。先续跑同一运行一次；若再次出现同样的文字，告诉控制器。 |
| `deploy_by_hand` | 执行 `next_command` 中针对该合并提交的部署命令。 |
| `deploy_unconfirmed` | 请部署方对照各目标的实际提交查明上次部署的结果。空回执会在续跑时再次触发此原因，由部署方根据核实的结果恢复。 |
| `main_moved` | 该提交已合并，但部署前 main 已不再停在它上面，通常是后续合并抢先。请部署方逐台核对主机是否已运行包含该提交的后续 main。 |
| `deploy_refused`、`release_mismatch` | 请部署方比对 main、部署指针和发布内容，按当前 main 处理失败的部署。 |

在自动交付的工作流仓库中，审阅控制器在运行记录中的 PR head 提交上签发 commit status。`normal` 订单要求 `88/review` 为 `success`。`high` 订单或改动命中高风险路径时，还要求 `88/blind` 为 `success`。签名通过后自动合并并按配置部署。`local_only`、`no_self_merge` 产品仓在 `done` / `prs_open`（含 `prs_open: no checks`）时交回开放 PR：记录的 head 上检查已全部通过，或间隔至少 60 秒的两次读取均无检查（仓库已关闭 GitHub Actions，且本次运行的开放 PR 都没有任何检查时，不等这 60 秒）；随后由产品 bot 真机验收并合并。

## Local PR test selection

要在本机复现托管 PR 上 plan 步骤的测试收窄（与 `.github/workflows/ci.yml` 中 Ubuntu plan 作业相同），可从仓库根目录操作。先导出合并基提交，例如 `export PR_BASE_SHA=替换为 PR 的 base 提交`。再准备输出文件，例如 `selection=/tmp/pr-tests`。第一步用改名列表驱动 `scripts/ci/select_pr_tests.py`：`git diff --name-only -z --no-renames --diff-filter=d "${PR_BASE_SHA}...HEAD" -- | python3 scripts/ci/select_pr_tests.py --runner-os Linux tests/test_deploy_gate.py tests/test_boundary.py tests/test_gates.py tests/test_vendor_legacy_smoke.py::VendorLegacySmokeTests::test_d_manifest_matches_vendored_files_bijection tests/test_policy.py tests/test_accept_policy.py tests/test_route.py tests/test_route_lanes_invalid.py tests/test_lane_caps.py tests/test_readme_paths.py tests/test_docs_cli.py tests/test_cli.py > "$selection"`。第二步把路径状态 diff 交给 `scripts/ci/changed_paths.py` 并追加到同一文件：`git diff --name-status -z -M "${PR_BASE_SHA}...HEAD" -- | python3 scripts/ci/changed_paths.py --runner-os Linux >> "$selection"`。这样得到的 NUL 分隔目标列表与 CI 在 PR 上生成的选择一致，适合在推送前做本地快验；它不能代替在 main 上跑全量 unittest。

## 看哪里最费事、修了有没有用

`python3 scripts/ops/flywheel.py` 汇总状态目录下 `entry` 里的运行记录，可选 `--state-dir` 和 `--days`（默认 7 天）。它只读：不写文件、不启动任何东西、不联网。读不了的运行文件夹会跳过，并打印个数。输出分三块：

- `ORIGINAL ORDERS`：按仓库列出最近 N 天和再往前 N 天的原始订单数、已交付数、没人插手就交付的数、仍未结束的数，以及交付耗时的中位数（分钟）。停下后改写重交的几次运行算一单，拆开的任务单连同各块也算一单。
- `CAUSES`：每个仓库最近 60 个有结果的订单里，被拒审（`refused`）和各停止原因（`stop` 加原因）命中多少单、平均每单多少分钟。`REAL` 表示反复出现且仍在发生，下面附最近命中的运行 ID；`quiet` 表示还不用处理。
- `REPAIRS`：修复某个原因的订单在正文里单独写一行 `Loop: <原因> in <不带 owner 的仓库名>, before <a> of <b>`，脚本据此看后续订单，给出 `keep`（有效）、`take back`（应撤回）、`wait`（订单还不够）或 `too few orders`（14 天仍不够）。修复从它的 PR 全部合并时算起，合并前不列出。撤回修复的订单写一行 `Loop: undo <原因> in <仓库名>`。

有 `REAL` 原因或有待撤回的修复时以 0 退出，没有时以 3 退出；只要还有修复在 `wait`，就以 3 退出。参数错误以 2 退出。

接替已停订单的新订单，应在正文里单独写一行 `Replaces: <被接替的运行 ID>`（至少前 8 位）。缺少这一行时，脚本按正文相似程度推断，可能漏认或错认。放在末尾的通用规则可用 `Rules for the work:` 或 `通用规则：` 单独起一行作标题，脚本会跳过这段再比较正文。
