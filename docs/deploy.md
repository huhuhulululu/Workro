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

审阅状态 context 默认为 `88/review`。可在 `$WORKRO_CONFIG_DIR/deploy.json` 中用 `"review_contexts": ["workro/review"]` 改为其他 context，由 `deploy-main.sh` 读取后以单个 `--review-context=<context>` 参数原样传给（以 `-` 开头的 context 也不会被误解析为选项） `DEST_ROOT` 中已安装的门禁，合并与发布均适用。没有该键或 `deploy.json` 确实不存在（`ENOENT`）时仍只认 `88/review`。只要 `deploy.json` 存在，就必须是可读的合法 JSON 对象；配置目录或文件无法检查（如无权限、路径中有非目录、符号链接环路或悬空链接）一律视为无效而非缺失；`review_contexts` 必须是 1 到 16 项、互不重复的非空可打印 ASCII 字符串，不得含首尾空白，否则以退出码 3 拒绝。context 名称按原样精确匹配，大小写或空白不同的状态不计入。每个 context 只看 GitHub 返回的最新一条状态，它必须为 `success`，创建者必须在 `trusted-actors` 中且为非机器人 `User`，更早的成功状态不能抵消最新的失败。配置多个 context 时，任意一个满足上述条件即通过；全部不满足才拒绝。只执行 `gh pr merge` 的 `--squash --match-head-commit` 形式。等待远端合并完成后再快进主干。

发布要求干净 HEAD 等于刚抓取的 origin/main。首次验证目标提交，此后验证自 `state/deploy-main/last-deployed` 以来的每个第一父链提交、对应合并 PR、合并者与审阅状态。只从 Git 提交提取 `bin catalog config scripts skills src vendor` 的普通文件。发布到 `DEST_ROOT/release`，切换目录期间可能短暂不可用。独立漂移检查以源仓库 HEAD 为准。只有输出 `drift=0` 且检查成功才记录游标；检查或记录失败会尝试恢复上一版。意外中断后先核实进程已退出，核对 `.stage.*` 中的 `previous`、当前版本和游标，再清理遗留的 `.deploy-lock`。退出码 1 表示漂移，2 表示环境或写入错误，3 表示门禁拒绝。

PR 在两种 Ubuntu Python 环境并行运行门禁、仓库边界、路由、策略及 CLI 等快速测试，单项作业上限 5 分钟。纯文档 PR 沿用泄露扫描。主干推送和手动触发继续在 Linux 和 macOS 矩阵运行全套测试，包括独立串行的驱动测试。
After each deploy, run workro doctor --start-check on that host; it must report the start check as enforced.
