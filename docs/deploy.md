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

审阅状态 context 默认为 `88/review`。可在 `$WORKRO_CONFIG_DIR/deploy.json` 中用 `"review_contexts": ["workro/review"]` 改为其他 context，由 `deploy-main.sh` 读取后以单个 `--review-context=<context>` 参数原样传给（以 `-` 开头的 context 也不会被误解析为选项） `DEST_ROOT` 中已安装的门禁，合并与发布均适用。没有该键或 `deploy.json` 确实不存在（`ENOENT`）时仍只认 `88/review`。只要 `deploy.json` 存在，就必须是可读的合法 JSON 对象；配置目录或文件无法检查（如无权限、路径中有非目录、符号链接环路或悬空链接）一律视为无效而非缺失；`review_contexts` 必须是 1 到 16 项、互不重复的非空可打印 ASCII 字符串，不得含首尾空白，否则以退出码 3 拒绝。context 名称按原样精确匹配，大小写或空白不同的状态不计入。每个所需 context 只看该精确头提交上 GitHub 返回的最新一条状态，它必须为 `success`，创建者必须为允许的非机器人 `User`，更早的成功状态不能抵消最新的失败。配置多个 context 时，**全部**必需 context 都必须同时满足条件（AND）；任意一项缺失或不满足即拒绝。

`workro-ship`、`scripts/ops/merge-pr.sh` 与部署门禁（`verify` 与 `merge`）共用 `scripts/lib/deploy_gate.py` 中的同一签名核验函数。普通级别 PR 在 `workro-ship` 与 `merge-pr.sh` 要求 `88/review`，高风险（high-tier）PR 同时要求 `88/review` 与 `88/blind`；部署门禁对普通 PR 要求全部已配置的 `review_contexts`，对高风险 PR 则同时要求全部已配置的 `review_contexts` 以及 `88/review` 与 `88/blind`。无论 PR 属于何种级别，只要头提交上存在 `88/blind` 状态，该状态就必须有效。当调用方声明为高风险（`workro-ship` 的任务风险或 `merge-pr.sh --tier high`）或 PR 变更路径命中 `high-tier-paths` 时，该 PR 判为高风险；路径规则只能上调级别不能下调。变更文件列表必须完整，否则拒绝：合并前逐页读取 GitHub PR files API 并核对总数是否等于 PR 的 `changed_files`；部署门禁则使用本地 `git diff` 对比已合并提交与其父提交；文件重命名同时按旧路径与新路径计数。`merge-pr.sh` 与部署门禁会打印所判定的级别及原因（调用方或命中的路径）。引擎绝不写入任何 `88/*` 状态。只执行 `gh pr merge` 的 `--squash --match-head-commit` 形式。等待远端合并完成后再快进主干。

## 可选门禁配置文件

在 `DEST_ROOT/state/deploy-main/` 下、`trusted-actors` 同级目录，可放置两个可选文件，均执行与 `trusted-actors` 相同的属主、权限 `0600` 与非符号链接普通文件校验：

- `trusted-signers`：每行一个 GitHub 登录名（支持空行与 `#` 注释，禁止 `[bot]`）。文件存在时，头提交上每个 `88/*` 状态名只认 GitHub 返回顺序中的最新一条：其创建者必须列在此文件中且必须与合并账户不同（`workro-ship` 与 `merge-pr.sh` 取 `gh` 当前登录账户，部署门禁取 PR 的 `merged_by`）；必需的 `88/*` 状态及任何出现的 `88/blind` 状态其最新一条还必须为 `success`。由于 GitHub commit status 的 context 不区分大小写，启用 `trusted-signers` 时仅大小写不同的 `88/*` 名称会先折叠为同一名称再取最新一条，且状态数组中的非对象元素或最新一条缺失/非法 creator 均直接拒绝；未启用 `trusted-signers` 时保持原有大小写精确匹配。全部登录名比较均不区分大小写；若合并账户或 `merged_by` 缺失则拒绝。这两条规则仅适用于 `88/*` context；其他非 `88/*` 的已配置 context 仍沿用 `trusted-actors`（便于由合并账户写入）。`trusted-actors` 仍决定谁可以合并。
- `high-tier-paths`：每行一条仓库相对路径或通配模式（支持空行与 `#` 注释），命中任意一条即把 PR 提升为高风险级别。匹配规则如下：所有模式均锚定在仓库根目录（不得以 `/` 开头）；单个 `*` 不跨 `/` 匹配；`**` 作为独立路径段可跨零层或多层目录；不含通配符的普通路径（如 `src/workro/ship.py` 或 `scripts/lib`）同时覆盖自身及其下所有路径；以 `/` 结尾的模式仅匹配目录内文件（如 `scripts/lib/` 匹配 `scripts/lib/deploy_gate.py`，不匹配名为 `scripts/lib` 的文件）。因此，裸后缀模式（如 `*.sh`）仅匹配仓库根目录下的文件（例如 `deploy.sh`），不会匹配子目录中的 `scripts/deploy-main.sh`；如需跨目录匹配后缀，应写为 `**/*.sh`。不支持以 `!` 开头的否定模式，也不支持花括号展开集合（`{...}`，即包含 `{` 或 `}` 的模式）；出现此类行一律按格式非法拒绝。

任一可选文件缺失（`ENOENT`）时，其对应规则保持关闭（`trusted-actors` 兼作签名者名单、不强制签名者与合并者分离；不启用基于路径的高风险提升），工具会输出一行提示说明哪项规则处于关闭状态。只要文件存在，若为空、不可读、格式非法、权限非 `0600`、属主不匹配或为符号链接，一律拒绝，绝不视为缺失。`workro-ship` 与 `merge-pr.sh` 按与 `engine_pin` 相同的顺序（`WORKRO_DEPLOY_ROOT`、`$WORKRO_CONFIG_DIR/deploy.json` 中的 `deploy_root` 或部署标记）解析部署根目录；若无法解析则给出具名原因并提示应设置的变量或配置项。

## 切换独立签名账户

代码合入本身不会改变现有签名行为，直至操作员完成以下步骤；如需回退，删除 `trusted-signers` 文件即可恢复既有规则。

1. 仓库所有者创建独立的 GitHub 账户，以能写入 commit status 的最小权限邀请加入仓库，并妥善保存该账户的令牌。
2. 仓库所有者使用该新账户在某个已关闭 PR 的头提交上写入一条测试 commit status，操作员确认返回结果中 `creator.login` 为新账户且 `creator.type` 精确为 `User`。
3. 安装前，操作员列出每台部署主机上配置的 `review_contexts`。若某主机列表中除 `88/review` 外还包含其他 context，必须确认对应合并路径会写入该 context（`merge-pr.sh` 不写入任何审阅 context），否则在同一操作步骤中将其移出列表，以免改为 AND 后阻断全部部署。操作员同时确认所有部署主机均已部署到最新 `main`（因为门禁会逐一核验自上次部署以来的每个 PR，写入 `trusted-signers` 后由旧账户签名的历史待部署 PR 将无法通过部署）。确认无误后，按既有的单文件安装流程在各主机安装新的门禁库，再写入 `high-tier-paths`，最后写入仅包含新账户登录名的 `trusted-signers`（权限 `0600`）。
4. 此后首个高风险 PR 仅在两条签名（`88/review` 与 `88/blind`）均由新账户签发时才允许合并；正式合并前应先用旧账户签名做一次演练核验并确认其被拒绝。

已知边界：在部署门禁处，合并账户通过网页端直接合并与通过 `workro-ship` 合并无法区分；门禁所能保证的是，缺少两条有效签名的高风险 PR 不会被部署。

发布要求干净 HEAD 等于刚抓取的 origin/main。首次验证目标提交，此后验证自 `state/deploy-main/last-deployed` 以来的每个第一父链提交、对应合并 PR、合并者与审阅状态。只从 Git 提交提取 `bin catalog config scripts skills src vendor` 的普通文件。发布到 `DEST_ROOT/release`，切换目录期间可能短暂不可用。独立漂移检查以源仓库 HEAD 为准。只有输出 `drift=0` 且检查成功才记录游标；检查或记录失败会尝试恢复上一版。意外中断后先核实进程已退出，核对 `.stage.*` 中的 `previous`、当前版本和游标，再清理遗留的 `.deploy-lock`。退出码 1 表示漂移，2 表示环境或写入错误，3 表示门禁拒绝。

PR 在两种 Ubuntu Python 环境并行运行门禁、仓库边界、路由、策略及 CLI 等快速测试，单项作业上限 5 分钟。纯文档 PR 沿用泄露扫描。主干推送和手动触发继续在 Linux 和 macOS 矩阵运行全套测试，包括独立串行的驱动测试。
After each deploy, run workro doctor --start-check on that host; it must report the start check as enforced.
