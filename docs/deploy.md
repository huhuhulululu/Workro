# 主干部署

从独立审阅过的干净主干克隆首次安装。运行环境需要 Bash、Python 3.9+、Git、rsync、diff 和已登录 GitHub 的 `gh`。每个仓库使用一个由当前用户拥有、组和其他人不可写的空目录，`DEST_ROOT` 必须是物理绝对路径，不能与源仓库重叠。请保留安装目录的独占写权限。首次安装前独立确认提交及四个脚本的内容。

```sh
export DEST_ROOT="$(cd "$deployment_directory" && pwd -P)"
source_tree="$(pwd -P)"
bash scripts/deploy-main.sh --repo example-org/demo --install-gate "$reviewed_main_sha" "$source_tree"
mkdir -p "$DEST_ROOT/state/deploy-main"
(umask 077 && printf '%s\n' operator reviewer > "$DEST_ROOT/state/deploy-main/trusted-actors")
```

将示例账户换成已批准的 GitHub 用户，每行一个。文件必须为本人所有、权限 `0600`。仓库也可由仓外 `$WORKRO_CONFIG_DIR/deploy.json` 的 `{"repo":"example-org/demo"}` 指定，命令行优先。安装会核对 GitHub origin、抓取的 main、HEAD 及提交内各脚本的 SHA-256，原子安装到 `DEST_ROOT/scripts` 并绑定仓库。后续始终从此处运行。更新信任根时，在新的独立目录重复人工审阅和首次安装。

```sh
gate="$DEST_ROOT/scripts/deploy-main.sh"
bash "$gate" --repo example-org/demo --merge-pr 7 --match-head-commit "$reviewed_pr_head" "$source_tree"
git -C "$source_tree" pull --ff-only origin main
bash "$gate" --repo example-org/demo "$source_tree"
SRC_ROOT="$source_tree" bash "$DEST_ROOT/scripts/drift-check.sh"
```

合并和发布分两次调用。合并要求完整 40 位 PR 头 SHA、目标 main、受信任的操作用户及最新审阅状态成功的受信任创建者，两者均须为非机器人 `User`。

审阅状态 context 默认为 `88/review`。可在 `$WORKRO_CONFIG_DIR/deploy.json` 中用 `"review_contexts": ["88/review", "workro/review"]` 指定所需的 context，由 `deploy-main.sh` 读取后逐项以单个 `--review-context=<context>` 参数原样传给（以 `-` 开头的 context 也不会被误解析为选项） `DEST_ROOT` 中已安装的门禁，合并与发布均适用。没有该键或 `deploy.json` 确实不存在（`ENOENT`）时，配置的必需名称默认为 `88/review`。只要 `deploy.json` 存在，就必须是可读的合法 JSON 对象；配置目录或文件无法检查（如无权限、路径中有非目录、符号链接环路或悬空链接）一律视为无效而非缺失；`review_contexts` 必须是 1 到 16 项、互不重复的非空可打印 ASCII 字符串，不得含首尾空白，否则以退出码 3 拒绝。每个所需 context 只看该精确头提交上 GitHub 返回的最新一条状态，它必须为 `success`，创建者必须为允许的非机器人 `User`，更早的成功状态不能抵消最新的失败。配置多个 context 时，**全部**必需 context 都必须同时满足条件（AND）；任意一项缺失或不满足即拒绝。

`workro-ship`、`scripts/ops/merge-pr.sh` 与部署门禁（`verify` 与 `merge`）共用 `scripts/lib/deploy_gate.py` 中的同一签名核验函数。`workro-ship` 与 `merge-pr.sh` 对所有级别都要求 `88/review`，调用方声明为高风险（`workro-ship` 任务风险或 `merge-pr.sh --tier high`）时还要求 `88/blind`；路径命中也将 PR 提升为高风险，四处门禁均要求高风险 PR 的两项签名。部署门禁还要求其配置的全部 `review_contexts`（默认 `88/review`）。无论 PR 属于何种级别，只要头提交上存在 `88/blind` 状态，该状态就必须有效。`merge-pr.sh` 为 PR 打印级别及原因。未安装 `high-tier-paths` 时，保留调用方声明的级别及原因 `merge_pr_tier_option`，未指定 `--tier` 时输出 `tier=unknown reason=tier_not_known`。已安装时，调用方声明高风险的原因仍为 `merge_pr_tier_option`，否则使用首个匹配条目的原文，无匹配时输出 `tier=normal reason=no_path_match`。`workro-ship` 不打印级别行；在部署门禁处，仅在未安装路径文件时输出级别未知（`tier=unknown reason=tier_not_known`）。读取头提交 statuses 最多翻页至 20 页（2000 条），超过 2000 条以 `statuses_page_limit_exceeded` 拒绝；多页读取后复检第 1 页首条 `id` 以确认快照一致，变动时重读一次，仍变动则以 `statuses_snapshot_unstable` 拒绝并提示稍后重试；恰好 100 条状态时会多请求一次第 2 页且返回空数组，这仍计作单页（不复检第 1 页，也不要求首条 `id`），该次额外请求以及该请求失败时的拒绝为既定行为。引擎绝不写入任何 `88/*` 状态。只执行 `gh pr merge` 的 `--squash --match-head-commit` 形式。等待远端合并完成后再快进主干。

## 合批上线

`workro-ship` 可以把二到四个任务合成一个合并请求，只跑一次门禁、只合并一次。工作流仓库的 `workro go` 每次上线和等锁重试前会查看本机队列，按入队顺序选取同仓库至多三个其他已签名的 PR 一起上线。若没有其他可用的 PR，就立即单独上线。若查明当前 PR 未随批次合并，运行会输出原因，本阶段改为单独上线。

手动合批时，按上线顺序为每个成员各传一次 `--batch`，文件格式与 `--queued` 相同。合批参数与单个合并请求的参数互斥。

```sh
bin/workro-ship --repo example-org/demo --batch first.json --batch second.json
```

每个成员先按 `--queued` 的规则核验，必需检查须为绿色。成员应已退出草稿状态，评审讨论最多 100 条且全部解决。调用随后在当前主干上生成提交链，用引擎自己的推送地址和凭据（`local-exec.json`）推送 `workro/batch-` 分支并打开合并请求，级别固定为 high，因此合批头提交需要 `88/review` 与 `88/blind` 两项签名。门禁和检查变绿后，签名最多再等二十分钟，且不超过 `--timeout`。合并前会重读全部条件，只合并本次调用生成的那个提交。成功后 `workro-ship` 输出批次号、门禁运行号和合并提交。各次 `workro go` 运行确认自己的提交已合入后，会在原 PR 留言并关闭它。加 `--check-only` 时只读核验，不推送、不打开、不触发也不关闭任何内容。

没有合并的批次会被关闭，不会重开或重建，其成员只能各自单独上线。调用中途被终止时，下一次可能合并的 `workro-ship` 调用（不论是否带 `--batch`）会先关闭遗留的批次；读不到或关不掉时以 `pr_unverified` 结束，可稍后重试。推送或打开合并请求缺少权限时以 `batch_right_missing` 结束。

已知限制：最后一次读取与合并之间的一秒内，有人在 GitHub 上手动合并或撤回签名，无法阻止，与现在的单个合并请求相同；事后的父提交与树核对能发现前一种情况。

## 可选门禁配置文件

在 `DEST_ROOT/state/deploy-main/` 下、`trusted-actors` 同级目录，可放置可选文件 `trusted-signers` 与 `high-tier-paths`，执行与 `trusted-actors` 相同的属主、权限 `0600` 与非符号链接普通文件校验：

- `trusted-signers`：每行一个 GitHub 登录名（支持空行与 `#` 注释，禁止 `[bot]`）。文件存在时，按以下规则判定生效状态：（a）对于必需的 `88/*` 名称以及只要出现的 `88/blind`，最新一条必须为 `success`，创建者须列在 `trusted-signers` 中且与合并账户不同（`workro-ship` 与 `merge-pr.sh` 取 `gh` 当前登录账户，部署门禁取 PR 的 `merged_by`）；`failure`、`pending` 或 `error` 无论由谁写入均不通过，同一签名者在 `success` 之后写入 `failure` 即撤回签名；（b）对于头提交上其余未要求的 `88/*` 名称，只校验最新一条的创建者（须在 `trusted-signers` 中且不得与合并账户相同），该条目的状态值本身不影响放行——如需撤回签名或阻断合并，必须把失败状态写到 `88/review` 或 `88/blind` 上，写到其他 `88/*` 名称上不会生效；（c）状态列表中非对象的元素一律直接拒绝，但 `creator` 仅对参与判定的条目校验（每个必需名称、`88/blind` 以及其余每个 `88/*` 名称的最新一条，缺失或非法时直接拒绝，绝不跳过并取下一条；既非 `88/*` 也非必需的条目如 `ci/build` 不校验 `creator`）；（d）“最新”严格指 GitHub API 返回顺序中的第一条，不按 `created_at` 排序；（e）大小写折叠（按 Unicode casefold 在取最新一条前折叠为同一名称）仅适用于 `88/*` 名称，其他名称按精确大小写比较。未安装 `trusted-signers` 时，除多页快照一致性复检与本节说明的既定变更外，其余行为保持基线语义（包括大小写精确匹配与跳过非对象元素）。登录名白名单（`trusted-actors`、`trusted-signers`）不做首尾空白裁剪，行首或行尾带空格的行都会直接拒绝；登录名仅接受完整匹配 GitHub 登录名格式的字符串，比较不区分大小写；若合并账户或 `merged_by` 缺失则拒绝。上述分离规则仅适用于 `88/*` context；其他非 `88/*` 的已配置 context 仍沿用 `trusted-actors`（便于由合并账户写入）。`trusted-actors` 仍决定谁可以合并。

`trusted-signers` 缺失（`ENOENT`）时，签名者分离规则保持关闭（`trusted-actors` 兼作签名者名单），工具会输出一行提示说明该规则已关闭。只要文件存在，若为空、不可读、格式非法、权限非 `0600`、属主不匹配或为符号链接，一律拒绝，绝不视为缺失。部署根目录下经由共用文件读取器读取的每个操作员文件（`trusted-actors`、`trusted-signers`、`high-tier-paths`、`last-deployed`、`scripts/repository`）均按原始字节读取，且其大小上限按字节数计算（基线曾转换换行并按字符数计数）；其中 `scripts/repository` 必须使用纯 LF 换行，含回车符（`\r`）会被拒绝（基线曾接受）。`workro-ship` 与 `merge-pr.sh` 按与 `engine_pin` 相同的三种来源和顺序（`WORKRO_DEPLOY_ROOT`、`$WORKRO_CONFIG_DIR/deploy.json` 中的 `deploy_root`、`$HOME` 下的部署标记）解析部署根目录；但此处有意比 `engine_pin` 更严格：核验器不自行展开 `~` 主目录（`WORKRO_CONFIG_DIR`、`WORKRO_DEPLOY_ROOT` 或 `deploy_root` 任何位置包含 `~` 时以具名原因拒绝），且在需要主目录（默认配置目录或部署标记）而 `HOME` 缺失或非绝对路径时以具名原因拒绝；对绝对路径其解析结果与 `engine_pin` 一致。

`high-tier-paths` 每行一个仓库相对路径。策略列表中的目录必须以 `/` 结尾，未以 `/` 结尾的条目只按文件匹配。目录条目匹配目录下的所有路径，也匹配恰好与目录同名的文件、符号链接或子模块。空行及以 `#` 开头的行忽略。条目禁止通配符 `* ? [ ] { } !`、反斜杠、不可打印字符、开头的斜杠或波浪号、首尾空白、空路径段及 `.`、`..` 段。文件内容必须与操作员 accept policy 中该仓库的 `high_risk_paths` 列表逐项同序，安装时由操作员核对。路径按 NFC、casefold、NFC 比较。文件缺失时输出一次关闭提示；文件为空、非法或无法安全读取时拒绝。

合并前按每个 PR 自己的完整文件列表判定，重命名计入新旧名称。部署验证逐一检查待部署提交相对于第一父提交的实际变更。安装 `trusted-signers` 后，两个部署门禁命令都要求配置的 `review_contexts` 自身含有 `88/review`（忽略大小写）；缺失时在第一次 API 请求前以 `required_review_missing` 拒绝。

## 切换独立签名账户

已安装的部署门禁即使没有 `trusted-signers` 也要求所有配置的名称均通过、任何已出现的 `88/blind` 均有效，并拒绝 `trusted-actors` 中首尾带空白的登录名。其余独立签名账户规则从安装 `trusted-signers` 起生效。移除 `trusted-signers` 即可再次关闭签名者分离规则。

1. 预先为独立签名账户配置写入 commit status 所需的最小权限，妥善保存令牌，并在已关闭 PR 的头提交上检查测试状态的创建者及其 `User` 类型。
2. 停止合并。将两台主机部署到最新 `main`，并在两台主机上安装新的门禁文件。
3. 核对两台主机的必需名称均含 `88/review`，且合并流程会写入列表中的每个名称。逐项核对路径列表后，先在两台主机安装 `high-tier-paths`，再在两台主机安装 `trusted-signers`。
4. 比对两台主机上安装的门禁与操作员名单文件，确认一致后，用旧账户签名做一次门禁演练，确认该签名被拒绝后再恢复合并。整个窗口内不得合并任何 PR，因为新规则会拒绝由旧账户签名的提交。

网页合并仅受部署门禁检查。部署时仅路径能提升级别，调用方单独声明的高风险无法从提交推知。部署门禁对所有待部署提交使用当时安装的路径列表；若因缺少 `88/blind` 被拒绝，在补做盲审后，将有效的 `88/blind` 写到对应 PR 的头提交，再次部署即可通过该项检查。

发布要求干净 HEAD 等于刚抓取的 origin/main。首次验证目标提交，此后验证自 `state/deploy-main/last-deployed` 以来的每个第一父链提交、对应合并 PR、合并者与审阅状态。只从 Git 提交提取 `bin catalog config scripts skills src vendor` 的普通文件。发布到 `DEST_ROOT/release`，切换目录期间可能短暂不可用。独立漂移检查以源仓库 HEAD 为准。只有输出 `drift=0` 且检查成功才记录游标；检查或记录失败会尝试恢复上一版。意外中断后先核实进程已退出，核对 `.stage.*` 中的 `previous`、当前版本和游标，再清理遗留的 `.deploy-lock`。退出码 1 表示漂移，2 表示环境或写入错误，3 表示门禁拒绝。

PR 在两种 Ubuntu Python 环境并行运行门禁、仓库边界、路由、策略及 CLI 等快速测试，每个测试作业上限 40 分钟，不运行 macOS 作业。纯文档 PR 沿用泄露扫描。推送到 main 不启动 CI。默认分支每天定时运行一次，也可以手动启动；两者都在 Linux 上用两种 Python 版本运行全套测试，包括独立串行的驱动测试，并在 macOS 上运行平台相关测试。

每次部署后在该主机（含次级/远端主机）运行 `workro doctor --start-check`，确认输出 `enforced: true`；若该主机同时承担运维配置或执行角色，运行 `workro doctor` 核查 `routing.json`、`repo-policy.json`（含 legacy 合并）、`config.json`、`local-exec.json`、本机活通道 CLI（`agent_command_missing`）及默认网关目录解析（`catalog_parse_failed`，仅在 `gateway_cmd` 已配置且本机可执行时检查；缺失的可选配置文件在次级主机不报错，存在但损坏/未封口时失败关闭）。

## 按主机部署并核验同一提交

首次安装门禁或将门禁安装到新目录时，安装步骤不包含 `deploy-host.sh`。操作员须在每台主机上从同一份独立审阅的提交单独安装该入口。

```sh
install -m 700 "$source_tree/scripts/deploy-host.sh" "$DEST_ROOT/scripts/deploy-host.sh"
```

安装部署专用公钥是操作员的独立步骤。在 `authorized_keys` 中将下例的路径替换为该主机实际的绝对路径，将 `<public-key>` 替换为已批准公钥的 Base64 部分。命令只接受 `deploy` 和 40 位小写提交 SHA。

```text
restrict,no-agent-forwarding,no-port-forwarding,no-pty,no-X11-forwarding,command="/absolute/deploy-root/scripts/deploy-host.sh" ssh-ed25519 <public-key>
```

在调用方的 `$WORKRO_CONFIG_DIR/deploy.json` 中按执行顺序配置 `hosts`。未设置配置目录时使用 `$HOME/.config/workro`。例如：

```json
{"hosts":[{"name":"A","transport":"local","deploy_root":"/absolute/deploy-root"},{"name":"B","transport":"ssh","alias":"route-b"}]}
```

`name` 是用于记录的中性标签，`alias` 是操作员 SSH 配置中的别名。两者仅可使用 ASCII 字母、数字、点、下划线和连字符，首字符不能为连字符。调用方须为该 SSH 别名设置 `IdentitiesOnly yes`，并用 `IdentityFile` 仅指定部署专用私钥，否则 SSH 可能先用普通密钥登录，部署专用密钥上的强制命令便不会生效，请求会交给普通 shell 执行。每个标签、别名和本地部署目录只能出现一次。上述两种传输各自只接受示例所列字段。文件缺失或对象没有 `hosts` 键时，命令报告 `stops_at_merge`。空列表或无效配置会拒绝执行。

```sh
python3 -B -m workro.deploy_hosts --repo "$repo" --commit "$merged_sha"
```

每次调用前都会重读 GitHub 主干。每台主机还会核对新克隆的提交和五个已安装的文件。游标已经等于请求提交时，只复查漂移、启动检查、发布内容哈希及最终游标和锁。首台失败即停止。全部主机通过后比较发布内容的 SHA-256；`release_mismatch` 表示各主机的发布内容不一致。先前已成功的主机保留其发布版本。

- `gate_reinstall_needed`：文件名只出现在该主机上 `deploy-host.sh` 的标准错误中，调用方不显示文件名，可在该主机上直接运行 `"$DEST_ROOT/scripts/deploy-host.sh" deploy "$merged_sha"` 查看。先备份已安装的文件，再从独立审阅过的目标提交中取出列出的每个文件，用 `install -m 700` 逐一装回 `$DEST_ROOT/scripts` 下的原相对路径（`lib/` 文件装回 `$DEST_ROOT/scripts/lib/`）。将每个装回文件的 SHA-256 与该提交中对应文件的 SHA-256 逐一比对，全部一致后在调用方重新运行部署命令。
- `host_unconfirmed`：应答丢失、超时或无效，本次调用到此结束。重新运行同一命令；主机会按实际游标决定是否需要发布。
- `host_busy`：等当前部署退出后重新运行。若锁遗留，先按上述中断恢复步骤核对进程、游标和发布目录。

## 不靠引擎撤回一次坏的合并

当一次合并把本仓库或引擎弄坏时，用人手、Git、`gh` 与下列两个脚本撤回，不调用 `workro go` 和 `workro-ship`。

1. 停止新上线：结束本仓库正在等待或正在上线的 `workro go` 运行，或等到没有任何运行正在上线；若之后 `main` 又移动，从第 4 步起用新的 `main` 重做。
2. 在干净克隆里：`git fetch origin`，`git switch -c revert-<short-sha> origin/main`，`git revert --no-edit <merge-sha>`。本仓库 squash 合并，勿加 `-m`；有冲突则手工解决，或先 revert 依赖它的后续合并。

   若合并拉取请求的标题以 `合批上线` 开头，对合并提交执行 revert 会撤回全部成员。若只需撤回其中一个成员，在同一干净克隆中按下列顺序操作：

   ```sh
   git fetch origin
   git fetch origin refs/pull/<合批拉取请求编号>/head
   git log --merges --format='%H %s' origin/main..FETCH_HEAD
   git switch -c revert-<short-sha> origin/main
   git revert -m 1 --no-edit <成员合并提交>
   ```

   其中的成员合并提交，即 `git log` 输出中主题以拟撤回成员拉取请求头 SHA 结尾的那一行；此处须加 `-m 1`，因为该提交是合并提交。

3. 推送前执行 `git diff origin/main HEAD`，差异应仅为拟撤回的那次变更；若出现更多内容则停止。然后 `git push -u origin HEAD`，再 `gh pr create --base main --title <标题> --body-file <正文文件>`（`gh pr create` 会询问标题与正文，非交互环境须带上 `--title` 与 `--body-file`）。
4. 启动门禁：`gh workflow run merge-gate.yml --ref main -f base_sha=<main 的 SHA> -f head_shas=<拉取请求头的 SHA>`，记下运行 id；等该运行与拉取请求的必需检查均变绿。
5. 审阅者看过差异后，在该头上设置签名 `88/review`；级别为 high 时还要 `88/blind`。
6. `WORKRO_OPS_REPO=<owner/name> WORKRO_OPS_ENGINE=<引擎检出目录> scripts/ops/merge-pr.sh --tier normal <拉取请求编号> <头 SHA> --run <运行 id>`。退出码 9 表示拒绝或未知原因：先读提示并查看 `main`，切勿盲目重试。
7. 各主机上：先在 shell 中设置 `DEST_ROOT`（该主机的部署根目录）。源检出为站在 `main` 上的干净克隆；若某主机尚无此类检出，先新建一次克隆。在源检出目录执行 `git pull --ff-only origin main`，再 `bash "$DEST_ROOT/scripts/deploy-main.sh" --repo <owner/name> "$source_tree"`；确认每台主机 `state/deploy-main/last-deployed` 已是新提交，且漂移检查输出 `drift=0`。
8. 若坏合并改动了 `scripts/deploy-main.sh` 或其安装的文件，先按上文 `gate_reinstall_needed` 把已安装文件装回，再执行第 7 步。
