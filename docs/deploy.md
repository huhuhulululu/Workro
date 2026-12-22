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

审阅状态 context 默认为 `88/review`。可在 `$WORKRO_CONFIG_DIR/deploy.json` 中用 `"review_contexts": ["workro/review"]` 改为其他 context，由 `deploy-main.sh` 读取后以单个 `--review-context=<context>` 参数原样传给（以 `-` 开头的 context 也不会被误解析为选项） `DEST_ROOT` 中已安装的门禁，合并与发布均适用。没有该键或 `deploy.json` 确实不存在（`ENOENT`）时仍只认 `88/review`。只要 `deploy.json` 存在，就必须是可读的合法 JSON 对象；配置目录或文件无法检查（如无权限、路径中有非目录、符号链接环路或悬空链接）一律视为无效而非缺失；`review_contexts` 必须是 1 到 16 项、互不重复的非空可打印 ASCII 字符串，不得含首尾空白，否则以退出码 3 拒绝。每个所需 context 只看该精确头提交上 GitHub 返回的最新一条状态，它必须为 `success`，创建者必须为允许的非机器人 `User`，更早的成功状态不能抵消最新的失败。配置多个 context 时，**全部**必需 context 都必须同时满足条件（AND）；任意一项缺失或不满足即拒绝。

`workro-ship`、`scripts/ops/merge-pr.sh` 与部署门禁（`verify` 与 `merge`）共用 `scripts/lib/deploy_gate.py` 中的同一签名核验函数。`workro-ship` 与 `merge-pr.sh` 对所有级别都要求 `88/review`，调用方声明为高风险（`workro-ship` 任务风险或 `merge-pr.sh --tier high`）时还要求 `88/blind`；部署门禁要求其配置的全部 `review_contexts`（默认 `88/review`）。无论 PR 属于何种级别，只要头提交上存在 `88/blind` 状态，该状态就必须有效。`merge-pr.sh` 为 PR 打印级别及标明其调用来源的原因（`reason=merge_pr_tier_option`），`workro-ship` 不打印级别行；在部署门禁处因没有调用方传入级别，输出行标明当前版本在此处级别未知（`tier=unknown reason=tier_not_known`）。读取头提交 statuses 最多翻页至 20 页（2000 条），超过 2000 条以 `statuses_page_limit_exceeded` 拒绝；多页读取后复检第 1 页首条 `id` 以确认快照一致，变动时重读一次，仍变动则以 `statuses_snapshot_unstable` 拒绝并提示稍后重试；恰好 100 条状态时会多请求一次第 2 页且返回空数组，这仍计作单页（不复检第 1 页，也不要求首条 `id`），该次额外请求以及该请求失败时的拒绝为既定行为。引擎绝不写入任何 `88/*` 状态。只执行 `gh pr merge` 的 `--squash --match-head-commit` 形式。等待远端合并完成后再快进主干。

## 可选门禁配置文件

在 `DEST_ROOT/state/deploy-main/` 下、`trusted-actors` 同级目录，可放置可选文件 `trusted-signers`，执行与 `trusted-actors` 相同的属主、权限 `0600` 与非符号链接普通文件校验：

- `trusted-signers`：每行一个 GitHub 登录名（支持空行与 `#` 注释，禁止 `[bot]`）。文件存在时，按以下规则判定生效状态：（a）对于必需的 `88/*` 名称以及只要出现的 `88/blind`，最新一条必须为 `success`，创建者须列在 `trusted-signers` 中且与合并账户不同（`workro-ship` 与 `merge-pr.sh` 取 `gh` 当前登录账户，部署门禁取 PR 的 `merged_by`）；`failure`、`pending` 或 `error` 无论由谁写入均不通过，同一签名者在 `success` 之后写入 `failure` 即撤回签名；（b）对于头提交上其余未要求的 `88/*` 名称，只校验最新一条的创建者（须在 `trusted-signers` 中且不得与合并账户相同），该条目的状态值本身不影响放行——如需撤回签名或阻断合并，必须把失败状态写到 `88/review` 或 `88/blind` 上，写到其他 `88/*` 名称上不会生效；（c）状态列表中非对象的元素一律直接拒绝，但 `creator` 仅对参与判定的条目校验（每个必需名称、`88/blind` 以及其余每个 `88/*` 名称的最新一条，缺失或非法时直接拒绝，绝不跳过并取下一条；既非 `88/*` 也非必需的条目如 `ci/build` 不校验 `creator`）；（d）“最新”严格指 GitHub API 返回顺序中的第一条，不按 `created_at` 排序；（e）大小写折叠（按 Unicode casefold 在取最新一条前折叠为同一名称）仅适用于 `88/*` 名称，其他名称按精确大小写比较。未安装 `trusted-signers` 时，除多页快照一致性复检与本节说明的既定变更外，其余行为保持基线语义（包括大小写精确匹配与跳过非对象元素）。登录名白名单（`trusted-actors`、`trusted-signers`）不做首尾空白裁剪，行首或行尾带空格的行都会直接拒绝；登录名仅接受完整匹配 GitHub 登录名格式的字符串，比较不区分大小写；若合并账户或 `merged_by` 缺失则拒绝。上述分离规则仅适用于 `88/*` context；其他非 `88/*` 的已配置 context 仍沿用 `trusted-actors`（便于由合并账户写入）。`trusted-actors` 仍决定谁可以合并。

`trusted-signers` 缺失（`ENOENT`）时，签名者分离规则保持关闭（`trusted-actors` 兼作签名者名单），工具会输出一行提示说明该规则已关闭。只要文件存在，若为空、不可读、格式非法、权限非 `0600`、属主不匹配或为符号链接，一律拒绝，绝不视为缺失。部署根目录下经由共用文件读取器读取的每个操作员文件（`trusted-actors`、`trusted-signers`、`last-deployed`、`scripts/repository`）均按原始字节读取，且其大小上限按字节数计算（基线曾转换换行并按字符数计数）；其中 `scripts/repository` 必须使用纯 LF 换行，含回车符（`\r`）会被拒绝（基线曾接受）。`workro-ship` 与 `merge-pr.sh` 按与 `engine_pin` 相同的三种来源和顺序（`WORKRO_DEPLOY_ROOT`、`$WORKRO_CONFIG_DIR/deploy.json` 中的 `deploy_root`、`$HOME` 下的部署标记）解析部署根目录；但此处有意比 `engine_pin` 更严格：核验器不自行展开 `~` 主目录（`WORKRO_CONFIG_DIR`、`WORKRO_DEPLOY_ROOT` 或 `deploy_root` 任何位置包含 `~` 时以具名原因拒绝），且在需要主目录（默认配置目录或部署标记）而 `HOME` 缺失或非绝对路径时以具名原因拒绝；对绝对路径其解析结果与 `engine_pin` 一致。

## 切换独立签名账户

代码合入本身不会改变现有签名行为，直至操作员完成以下步骤；如需回退，删除 `trusted-signers` 文件即可恢复既有规则。操作员应仅在后续基于路径的级别判定工单在两台部署主机都部署完成后再安装 `trusted-signers`；在此之前部署门禁无法识别高风险 PR，沿用既有人工签名流程。

1. 仓库所有者创建独立的 GitHub 账户，以能写入 commit status 的最小权限邀请加入仓库，并妥善保存该账户的令牌。
2. 仓库所有者使用该新账户在某个已关闭 PR 的头提交上写入一条测试 commit status，操作员确认返回结果中 `creator.login` 为新账户且 `creator.type` 精确为 `User`。
3. 安装前，操作员列出每台部署主机上配置的 `review_contexts`。若某主机列表中除 `88/review` 外还包含其他 context，必须确认对应合并路径会写入该 context，否则在同一操作步骤中将其移出列表，以免改为 AND 后阻断全部部署。操作员同时确认两台主机均已部署到最新 `main`（写入 `trusted-signers` 后由旧账户签名的 PR 将无法通过部署）。确认无误后，按既有的单文件安装流程在各主机安装新的门禁库，再写入包含新账户登录名的 `trusted-signers`（权限 `0600`）。
4. 此后首个高风险 PR 仅在两条签名（`88/review` 与 `88/blind`）均由新账户签发时才允许合并；正式合并前应先用旧账户签名做一次演练核验并确认其被拒绝。

已知边界：在部署门禁处，合并账户通过网页端直接合并与通过 `workro-ship` 合并无法区分，且本版本中部署门禁不知道 PR 的风险级别。

发布要求干净 HEAD 等于刚抓取的 origin/main。首次验证目标提交，此后验证自 `state/deploy-main/last-deployed` 以来的每个第一父链提交、对应合并 PR、合并者与审阅状态。只从 Git 提交提取 `bin catalog config scripts skills src vendor` 的普通文件。发布到 `DEST_ROOT/release`，切换目录期间可能短暂不可用。独立漂移检查以源仓库 HEAD 为准。只有输出 `drift=0` 且检查成功才记录游标；检查或记录失败会尝试恢复上一版。意外中断后先核实进程已退出，核对 `.stage.*` 中的 `previous`、当前版本和游标，再清理遗留的 `.deploy-lock`。退出码 1 表示漂移，2 表示环境或写入错误，3 表示门禁拒绝。

PR 在两种 Ubuntu Python 环境并行运行门禁、仓库边界、路由、策略及 CLI 等快速测试，单项作业上限 5 分钟。纯文档 PR 沿用泄露扫描。主干推送和手动触发继续在 Linux 和 macOS 矩阵运行全套测试，包括独立串行的驱动测试。
After each deploy, run workro doctor --start-check on that host; it must report the start check as enforced.
