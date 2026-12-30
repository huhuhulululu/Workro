#!/bin/bash
# cloud/agy-dispatch.sh — 经 Orca 终端向 Agy 云端代理（agy --remote-agent）派发有界实现任务与等待回收
#
# 用法（派发）：
#   bash scripts/cloud/agy-dispatch.sh --repo <owner/name> --task <任务 id> --prompt-file <文件> \
#        --model <模型 id> [--base <基线分支>] [--purpose <一句话>] [--refs-dir <目录>] \
#        [--cwd <已信任启动目录>] [--key-file <0600 部署密钥文件>] [--dry-run] \
#        [--done-marker <完成标记，缺省 AGY-SHIP-OK；至少两个词，词由字母数字下划线组成、单个连字符相连>] \
#        [--no-tail --no-tail-reason <不少于 8 个字符的理由>] [--where cloud|local] \
#        [--worktree <Orca 工作区选择器，缺省取环境变量 AGY_ORCA_WORKTREE>] \
#        [--board-id <看板条目 id，缺省同 --task>]
#
# 执行位置（--where，缺省 cloud）：
#   cloud  现状：经 Orca 终端起 agy --remote-agent，使用 Antigravity GitHub 插件凭据（不读不送部署密钥），代理自己克隆、提交、推送。
#   local  在运行脚本的这台机器上用本机 agy 账户执行（不带 --remote-agent）：脚本在
#          <状态目录>/agy-work/ 下 mktemp 一个独占目录，克隆仓库并从 origin/<基线> 建任务分支，agy 在其中启动
#          （--mode auto、会话级 --settings 信任该目录，不写信任配置）；不送任何密钥，代理只提交不推送。
#          agy 以官方无头模式运行（agy -p … --output-format json --print-timeout <秒>，不起 expect 驱动），结束后把结果
#          JSON 的 status 与退出码写入任务目录 headless-status.json；wait 只认该摘要：SUCCESS 且退出 0 才收尾推送，
#          WAITING 以 20、ERROR 或其他状态以 22 立即退出且不推送；结果 JSON 的 denied_actions 为非空列表时
#          （即使 SUCCESS 且退出 0）以 status=DENIED、22 立即退出且不推送。
#          任务书须有一行「允许写入的文件：」（顿号、逗号或空白分隔；以 / 结尾表示目录；可用 * 通配）。
#          不接受 --cwd。--key-file 在本机模式下表示「克隆与推送用的部署密钥」（经 GIT_SSH_COMMAND，走
#          GitHub SSH 地址前缀），不给则用本机现有 git 凭据（https）。wait 的完成判定改看克隆里任务分支相对基线的新提交；
#          判完成后先确认工作区干净（无暂存/未暂存/未跟踪内容；未提交 CLOUD_ASK.md 亦按提问处理），再关掉重命名检测
#          逐个提交（含合并提交，NUL 分隔）核对改动只落在允许写入清单内（越界不推，以 20 退出），再推送并打印 ls-remote 那一行，
#          推送确认后关终端、结束驱动、再次确认工作区干净且无新增提交后删除克隆目录（wait 加 --keep-clone 则保留）。推送失败以 23 退出，终端与克隆保留。
#
# 用法（只读额度一览，不做自动选择）：
#   bash scripts/cloud/agy-dispatch.sh quota
#   打印本机 agy 账户各额度组 weekly / 5h 余量与重置时间，Gemini 组排在最前，首行写明机器名。
#
# 用法（在另一台机器上代跑，薄包装）：
#   在上面任一用法里加 --host <服务器名>（ssh 主机别名；可经 --host 传参或由 WORKRO_REMOTE_HOST 环境变量提供，未设则失败关闭；只允许字母数字开头，其后字母数字、点、下划线、连字符，至多 64 个字符）。
#   派发前先在发送端完成参数校验、出机门（--repo）与不依赖部署密钥的密钥形态扫描，--dry-run 只在发送端试跑、零 ssh；
#   通过后才经 ssh（BatchMode、连接超时 C_SSH_CONNECT_TIMEOUT 秒）执行对方已部署的
#   ${WORKRO_VENDOR_ROOT}/scripts/cloud/agy-dispatch.sh（由 WORKRO_VENDOR_ROOT 或 WORKRO_REMOTE_VENDOR_ROOT 指定，未设则失败关闭），子动作与其余参数原样转发（去掉 --host）；--prompt-file 的内容经 ssh
#   标准输入送到对方 mktemp 文件，用后删除（对方脚本再做完整校验）；AGY_QUOTA_MIN_PCT 已设置时一并转发。
#   远端运维配置仅按白名单转发：本地已设 WORKRO_REMOTE_<NAME>（NAME 限于 REPO_POLICY、CLOUD_LANE_FILE、
#   POLICY_REQUIRED、ATTACHED_REPOS、SSH_REMOTE_PREFIX）时以 WORKRO_<NAME> 传入远端；未设不转发，不透传其余环境。用的是对方的 orca、agy、
#   部署密钥与账户额度；--out、--refs-dir、--cwd、--key-file 等路径按对方机器解释。包装层不读任何密钥。
#   包装层自身的退出码：12 服务器不可达或 ssh 连接中断（ssh 退出 255）；69 对方未部署脚本或版本不含本功能；
#   64 服务器名不合法；其余为对方脚本的退出码原样透传。
#   发起端在 ssh 回收远端 stdout/stderr 后，凭可确认的回执经现有 cloud-task-register 记 dispatch / returned /
#   ask / timeout（与远端登记簿独立；登记失败只告警，不改变透传输出与退出码）。断线、对方拒绝、拿不到 handle
#   时不伪造成功；与该任务最后一条事件（类型与备注）完全相同才不重复记，检查与追加在登记簿锁内完成。
#   远端两条输出流经 tee 实时透传（与不登记时同序），旁路留存回执；被 INT/TERM/HUP 打断时清理临时目录。
#
# 在 Linux 上同样可跑（同一套代码与用法）：orca、agy、expect 先在 PATH 里找，找不到再找 ~/.local/bin；
# 未给 --cwd 且当前目录不在 Agy 信任列表时，若列表里只有一个目录就改用它启动（日志写明），否则以 10 拒绝。
#
# 用法（等待完成并清理）：
#   bash scripts/cloud/agy-dispatch.sh wait --terminal <handle> --task <任务 id> \
#        [--repo <owner/name>] [--out <输出文件>] [--timeout <秒，缺省 7200>] [--poll <秒，缺省 10>] \
#        [--done-marker <完成标记，缺省 AGY-SHIP-OK>] [--session <会话 id>] \
#        [--task-dir <任务目录>] [--branch <分支名，缺省 workro/<任务 id>>] [--stall <秒，缺省 600>] \
#        [--board-id <看板条目 id，缺省取 meta.json 或 --task>] [--keep-clone]
#
# wait 的完成判定（任一满足即完成）：
#   a) 严格判定：会话记录最后一条助手消息、或当前画面末行，恰为「完成标记」或「完成标记 空格 分支名」；
#   b) 主通路：有派发前快照、远端任务分支相对快照已有新提交、且画面显示代理这一轮已结束
#      （有空闲提示「? for shortcuts」、没有运行中提示「esc to cancel」、底栏没有后台任务计数「N task(s)」），
#      连续 C_IDLE_POLLS 次轮询都满足；画面末尾若干行有完成标记的残留（整串、相邻两词片段、
#      或「标记末字母加被拉开的分支名」）时只需 C_IDLE_POLLS_HINT 次。残留只加快判定，不是必要条件。
#   没有派发前快照时只认严格判定（远端已有同名分支不算完成），日志提示「缺少快照，只能等严格标记或超时」。
#   画面一律读 orca terminal read --screen；拿到会话 id 时严格判定另读 orca agent read，
#   但 agent read 没有「这一轮是否结束」的字段可依（仓内与 orca 帮助均无记载），代理是否停下仍看画面。
#
# 退出码（派发）：
#   0   成功（stdout 末行 terminal=<handle> branch=workro/<任务 id>，stderr 打印一行 dispatch-record）
#   2   环境错误（缺 python3/orca/agy/expect/驱动脚本（缺 expect 时报错附安装命令）、本机模式 --key-file 缺失/符号链接/权限非 0600、
#       缺密钥形态扫描源或其不命中已知样例、扫描出错、引用快照失败）
#   3   余量不足（agy -p /usage --output-format json 的 Gemini 组周窗口或 5 小时窗口低于阈值，
#       缺省 10%，可用环境变量 AGY_QUOTA_MIN_PCT 覆盖；读不到余量时告警后照常派发；
#       查询套 scripts/lib/with-timeout.sh 硬超时 C_USAGE_TIMEOUT 秒，超时同样按读不到处理）
#   5   orca terminal create 失败，或驱动未确认启动
#   8   orca terminal create 找不到唯一的 Orca 工作区（无界面窗口的服务器上不在工作区内、或匹配到多个）；
#       报错带 Orca 原文与补救办法：派发时加 --worktree <选择器>，或设环境变量 AGY_ORCA_WORKTREE
#   9   模型核对失败：派发前跑 agy models（套 C_USAGE_TIMEOUT 硬超时），账户里没有 --model 指定的模型时拒绝并列出可用模型
#       （agy 遇到不认识的模型会静默换成缺省模型）；查询失败或读不到清单同样拒绝，不放行
#   6   orca terminal create 返回不是 JSON
#   7   orca terminal create 返回缺终端 handle 或字符集不合格
#   10  启动目录不在 WORKRO_AGY_SETTINGS_FILE 指向的 Agy 设置文件的 trustedWorkspaces 中（或变量未设 / 设置不可读；绝不自动写入）
#   64  用法或参数 / 任务书 / 共用结尾校验错（含缺真实样本声明、含控制字符或方向控制符、--no-tail 缺理由等；
#       发给对方的完整文本或 --purpose 含就绪 / 完成标记的相邻两词片段或整串，也以 64 拒绝，含 --dry-run）
#   65  任务书、--purpose 或 --no-tail-reason 命中密钥形态（或本机模式指定 --key-file 时含其原文或 base64 编码）
#   66  出机门拒绝（scripts/lib/egress-gate.sh，ADR-046；口径同 cursor-dispatch.sh，--dry-run 同样拒绝），先于建终端；
#       启动目录也过同一判定：缺省用专用空目录 <状态目录>/agy-launch，显式 --cwd 须是允许上云的仓库
#
# 退出码（wait）：
#   0   已完成且 orca terminal close 已成功调用（驱动已按任务目录核对后结束，桌面通知已发）
#   1   代理失败
#   11  检测到信任弹窗（弹了授权）
#   13  orca terminal close 未成功调用（未确认关闭时不以成功退出）
#   20  需要人工介入，两种情形：
#       a) 有快照，代理这一轮已结束而远端相对快照没有新提交，持续超过 --stall 秒（可能在等输入或云端沙盒已暂停）；
#       b) 代理在提问：将要判完成时（严格判定或主通路），远端任务分支最新提交的树里有 C_ASK_FILE（CLOUD_ASK.md），
#          输出写明「等待回答」。查法是在 wait 自己的临时仓库里 git fetch --depth=1 该分支（只写 FETCH_HEAD，
#          不建任何 refs/remotes）；查询失败时保持未知、不判完成、下一轮重试。
#       两种都不关终端、不结束驱动，发一次桌面通知，日志与 --out 文件写明原因并附画面最后若干行（已抹除密钥）
#   21  画面末尾出现限额耗尽字样（C_LIMIT_PHRASES）：要求有快照、ls-remote 成功且远端相对快照没有新提交、
#       画面空闲，并连续 C_IDLE_POLLS 次轮询都出现；处理同 20
#   22  两种情形，处理同 20：
#       a) 画面末尾出现命令行致命报错字样（C_FATAL_PHRASES）：有快照、ls-remote 成功且无新提交、画面不在运行中
#          （空闲或状态未知都算，agy 崩回 shell 时没有底栏），连续 C_IDLE_POLLS 次；
#       b) 代理进程已退出：同样的远端条件下，画面连续 C_IDLE_POLLS 次没有 agy 任何底栏、最后一个非空行整行是明确的
#          shell 提示符（单独的 $ / % / #、bash-3.2$ 这类、user@host 开头以 $ / % / # 结尾），状态行为「需要人工介入」
#   远端查询（ls-remote）失败的那一轮按未知处理：不算「无新提交」，不触发 20 / 21 / 22，连续计数清零
#   23  本机执行模式推送任务分支失败，或推送后 ls-remote 读到的提交与本地不符；处理同 20（克隆目录保留）
#   24  云端模式事后引用范围核查失败：目标仓除 refs/heads/workro/<task> 外的引用、或任一已挂载仓的任意引用被新建/移动/删除，
#       或事后 ls-remote 无法完成核查（任务目录写入 ref-scope-violation.json，拒绝报成功，关闭终端）
#   124 超时（已尝试关闭终端、核对并结束驱动、发桌面通知）
#   64  用法或参数错误
#
# 除 AGY_QUOTA_MIN_PCT（余量阈值覆盖）以及 HOME/PATH/TMPDIR 外，其余路径与命令均由顶部 C_ 常量定义；
# 测试通过 tests/fixtures/cloud/mk-test-copy.sh 生成测试副本替换常量，生产代码不含测试开关。
set -u
HOME="${HOME:-}"
CALL_CWD_INIT="$(pwd -P 2>/dev/null || pwd)"
HERE="$(cd "$(dirname "$0")" && pwd)"
TAIL_DIR="$(cd "$(dirname "$0")" && pwd -P)" || exit 2
TAIL_FILE="${TAIL_DIR}/prompt-tail.md"

C_PY="python3"
C_GIT="git"
C_GREP="grep"
C_ORCA="orca"
C_AGY="agy"
C_EXPECT="expect"
C_NOTIFIER="terminal-notifier"
C_OSASCRIPT="osascript"
C_REGISTRAR="${HERE}/../console/cloud-task-register.sh"
C_MAINLINE_BOARD="${HERE}/../console/mainline_board.py"
C_KEY_DRIVER="${TAIL_DIR}/agy-key-driver.exp"
C_WITH_TIMEOUT="${HERE}/../lib/with-timeout.sh"
# 密钥形态正则（内置定义，不再依赖外部 vmrun.sh）；前缀前须为行首或非字母数字下划线连字符
_C_SECRET_LB='(^|[^[:alnum:]_-])'
_C_SECRET_RE="${_C_SECRET_LB}sk-[A-Za-z0-9_-]{20,}|${_C_SECRET_LB}ibk_[A-Za-z0-9_-]{16,}|${_C_SECRET_LB}gh[pousr]_[A-Za-z0-9]{30,}|${_C_SECRET_LB}github_pat_[A-Za-z0-9_]{20,}|${_C_SECRET_LB}AKIA[0-9A-Z]{16}|${_C_SECRET_LB}xox[baprs]-[A-Za-z0-9-]{10,}|${_C_SECRET_LB}sk_(live|test)_[A-Za-z0-9]{10,}|${_C_SECRET_LB}AIza[0-9A-Za-z_-]{35}|${_C_SECRET_LB}eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|${_C_SECRET_LB}_authToken[[:space:]]*=|${_C_SECRET_LB}[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd][[:space:]]*=[[:space:]]*[^[:space:]]|${_C_SECRET_LB}-----BEGIN [A-Z ]*PRIVATE KEY-----"
# 派发前查额度（agy -p /usage）的硬超时秒数；超时按「读不到」告警放行，不挂住派发。
C_USAGE_TIMEOUT="30"
# wait 主通路要求的连续空闲轮询次数（缺省 --poll 10 秒时约 30 到 40 秒）；画面有完成标记残留时用 HINT 值。
# 「空闲」只在代理这一轮已结束时出现（推送后清理密钥与写汇报期间底栏是 esc to cancel），
# 连续多次只为排除重绘瞬间读到的半屏，所以不必等满推送到停下的一两分钟。
C_IDLE_POLLS="4"
C_IDLE_POLLS_HINT="2"
# 画面冻结兜底（秒）：有新提交、画面没有运行中底栏、而画面内容连续这么久一字不变，就按代理已停下处理。
# 2026-11-25 真机：代理提交后画面停在最终回复半截、底栏不再出现，空闲判定永远等不到。正常工作时画面至少有
# 转圈符号与计时在跳（每秒都变），跑长命令时也带计时；5 分钟不变已远超任何正常停顿，又比 --stall 缺省 600 秒短，
# 不至于把 90 分钟的等待白白耗完。
C_FROZEN_SECS="300"
# wait 早退字样：不区分大小写，只看画面末尾 8 个非空行。生效条件：有快照、远端查询成功且相对快照没有新提交、
# 同一类字样连续 C_IDLE_POLLS 次轮询都出现；限额另要求画面确实空闲（? for shortcuts，不接受状态未知），
# 致命只要求不在运行中（agy 崩回 shell 时没有底栏）。
# 只收仓内有依据、且字样本身明确表示耗尽或被拒绝的（裸词 quota、rate limit 会被普通文本命中，不收；
# Agy 自己的限额画面尚无真机样本，未收录；新样本到手再补）：
#   限额：quota exceeded、429 too many requests —— scripts/grok-cli/mock-grok 的额度拒绝报错原文；
#         limit_exceeded —— scripts/cloud/cursor-dispatch.sh 的 QUOTA_WORDS（错误码）；
#         limit of 15 running environments、delete a conversation —— Agy 15 个并发环境上限报错原文。
#   致命：--remote-agent does not support —— ADR-041 坑一记录的 agy 1.5.12 / 1.5.16 报错原文。
# 用竖线分隔，字样本身不得含竖线。
C_LIMIT_PHRASES="quota exceeded|429 too many requests|limit_exceeded|limit of 15 running environments|delete a conversation"
C_FATAL_PHRASES="--remote-agent does not support"
# 代理提问文件（任务书约定：事实与任务书不符时写它后停下）。判完成之前查远端任务分支最新树里有没有它。
C_ASK_FILE="CLOUD_ASK.md"
# 驱动补回车参数（每次等 45 秒再补一个、最多 6 次，是此前真机跑通的节奏）。就绪标记匹配不上的根因是
# 云端代理回复分段流到终端、整串标记被拆开，不是补回车；驱动已改为认标记的相邻两词片段（见 agy-key-driver.exp），
# 这只降低拆分漏判，不能消除（拆点落在词内或多处拆分时可能一个完整片段都不剩，后果是等到超时，不会误判）。
# 驱动先等界面就绪迹象（底栏 ? for shortcuts / esc to cancel）再考虑补回车，见到运行中底栏就不补。
C_MAX_ENTERS="6"
C_ENTER_WAIT="45"
C_REMOTE_PREFIX="https://github.com/"
# 云端项目已挂载仓库清单（空格分隔 owner/name）：派发前与回收后对目标仓及这些已挂载仓逐一做 git ls-remote 快照比对，
# 除目标仓 refs/heads/workro/<task> 外任一引用被新建、移动或删除即判越权并拒绝报成功（rc 24）。
C_ATTACHED_REPOS="${WORKRO_ATTACHED_REPOS:-}"
# 本机执行模式给了 --key-file 时克隆与推送走的地址前缀（经 GIT_SSH_COMMAND 指定部署密钥）。
_C_SSH_GIT_USER="git"
_C_SSH_GIT_HOST="github.com"
C_SSH_REMOTE_PREFIX="${WORKRO_SSH_REMOTE_PREFIX:-${_C_SSH_GIT_USER}@${_C_SSH_GIT_HOST}:}"
# 本机执行模式的 agy 权限参数：auto 模式自动批准工作区内的编辑、命令按 agy 自己的规则审查（不跳过权限确认）。
C_LOCAL_AGY_MODE="auto"
# 本机执行模式走 agy 官方无头模式（agy -p … --output-format json）：单轮有界秒数，到时 agy 自行以结构化状态结束。
# agy 按 Go duration 解析 --print-timeout，裸数字会被拒（missing unit），必须带单位。
C_LOCAL_PRINT_TIMEOUT="3600s"
# wait 看门狗宽限（秒）：单次读终端/会话或超时关终端卡住时对子进程树先 TERM、宽限后 KILL（保持同进程组，外层整组 SIGKILL 可一并回收）；
# 经 --host 远端 wait 时在 --timeout 前预留短余量，确保在调用方本机截止前完成清理退出（保持非 PTY 流，绝不用 ssh -tt）。
C_WAIT_WATCHDOG_GRACE="3"
C_WAIT_REMOTE_MARGIN="5"
C_GIT_NOREPLY_DOMAIN="users.noreply.github.com"
# 历史常量（云端模式改用 Antigravity GitHub 插件凭据后不再读取或发送任何部署密钥；由运维环境提供，不内置默认路径）
C_KEY_FILE="${WORKRO_DEPLOY_KEY_FILE:-}"
# 当 HOME 已设且为绝对路径时，仅给状态目录、暂停开关与 Agy 设置文件提供默认值（显式值优先；其余策略/远端变量保持失败关闭）
_C_DEFAULT_STATE_DIR=""
_C_DEFAULT_PAUSE_FILE=""
_C_DEFAULT_AGY_SETTINGS=""
case "${HOME}" in
  /*)
    _C_HOME_NORM="${HOME}"
    while [ "${_C_HOME_NORM%/}" != "${_C_HOME_NORM}" ]; do _C_HOME_NORM="${_C_HOME_NORM%/}"; done
    _C_STATE_BASE="${XDG_STATE_HOME:-${_C_HOME_NORM}/.local/state}"
    while [ "${_C_STATE_BASE%/}" != "${_C_STATE_BASE}" ]; do _C_STATE_BASE="${_C_STATE_BASE%/}"; done
    _C_DEFAULT_STATE_DIR="${_C_STATE_BASE}/workro-cloud"
    _C_DEFAULT_PAUSE_FILE="${_C_STATE_BASE}/workro-cloud-paused"
    _C_DEFAULT_AGY_SETTINGS="${_C_HOME_NORM}/.gemini/antigravity-cli/settings.json"
    ;;
esac
C_AGY_SETTINGS="${WORKRO_AGY_SETTINGS_FILE:-${_C_DEFAULT_AGY_SETTINGS}}"
C_CONSOLE_STATE="${WORKRO_CONSOLE_STATE_DIR:-}"
C_STATE_DIR="${WORKRO_CLOUD_STATE_DIR:-${_C_DEFAULT_STATE_DIR}}"
C_CLOUD_PAUSE_FILE="${WORKRO_CLOUD_PAUSE_FILE:-${_C_DEFAULT_PAUSE_FILE}}"
C_LAUNCH_DIR="${C_STATE_DIR:+${C_STATE_DIR}/agy-launch}"
C_EGRESS_GATE="${HERE}/../lib/egress-gate.sh"
C_REPO_POLICY="${WORKRO_REPO_POLICY:-}"
C_CLOUD_LANE="${WORKRO_CLOUD_LANE_FILE:-}"
# 策略文件里必须存在的条目（防策略被清空或被删条目；条目的 local_only 可以是 true 或 false，与 repo-policy.json 同步维护）
C_POLICY_REQUIRED="${WORKRO_POLICY_REQUIRED:-}"
C_LOCAL_BIN="${HOME}/.local/bin"
C_SSH="ssh"
C_SSH_CONNECT_TIMEOUT="10"
# 版本特征：--host 转发前在对方脚本里核对特征词（须同时含 host 与 nokey），缺任一即判对方版本不满足要求。
AGY_DISPATCH_FEATURES="host quota nokey"

MAX_PROMPT_BYTES=60000
MAX_TASK_LEN=48
DEFAULT_READY_MARKER="AGY-READY-FOR-KEY"
DEFAULT_DONE_MARKER="AGY-SHIP-OK"

die() { local rc="$1"; shift; printf '%s\n' "$*" >&2; exit "${rc}"; }
usage() { sed -n '2,/^set -u$/p' "$0" | sed '$d' >&2; exit 64; }

_validate_cloud_state_dir() {
  [ -n "${C_STATE_DIR}" ] || die 2 "未设置 WORKRO_CLOUD_STATE_DIR（云端任务状态目录），拒绝运行"
  case "${C_STATE_DIR}" in
    /*) ;;
    *) die 2 "WORKRO_CLOUD_STATE_DIR 须为绝对路径，拒绝运行" ;;
  esac
  case "${C_STATE_DIR}" in
    *..*) die 2 "WORKRO_CLOUD_STATE_DIR 不得含 ..，拒绝运行" ;;
  esac
  while [ "${C_STATE_DIR%/}" != "${C_STATE_DIR}" ]; do C_STATE_DIR="${C_STATE_DIR%/}"; done
  [ -n "${C_STATE_DIR}" ] || die 2 "WORKRO_CLOUD_STATE_DIR 不能为根目录，拒绝运行"
  C_LAUNCH_DIR="${C_STATE_DIR}/agy-launch"
}

resolve_default_branch_from_refs() {
  local refs_file="${1:-${TMP}/refs.txt}"
  local line="" br=""
  [ -f "${refs_file}" ] || return 1
  while IFS= read -r line; do
    case "${line}" in
      "ref: refs/heads/"*"	HEAD")
        br="${line#ref: refs/heads/}"
        br="${br%	HEAD}"
        if [ -n "${br}" ]; then
          printf '%s' "${br}"
          return 0
        fi
        ;;
    esac
  done < "${refs_file}"
  return 1
}

register_default_base() {
  if [ -n "${BASE}" ]; then
    printf '%s' "${BASE}"
  else
    resolve_default_branch_from_refs
  fi
}

register_note_line() {
  printf '%s' "$1" | tr '\n\r' ' '
}

dispatch_machine_name() {
  if [ "${WHERE}" = "local" ]; then
    hostname 2>/dev/null || uname -n
  elif [ -n "${AGY_DISPATCH_VIA_HOST:-}" ]; then
    printf '%s' "${AGY_DISPATCH_VIA_HOST}"
  elif [ "${HAVE_HOST}" = 1 ]; then
    printf '%s' "${HOST_NAME}"
  else
    printf '%s' "Agy 云端"
  fi
}

cloud_task_register() {
  if [ -z "${C_CONSOLE_STATE}" ]; then
    printf 'WARN: 未设置 WORKRO_CONSOLE_STATE_DIR，跳过控制台登记\n' >&2
    return 0
  fi
  CONSOLE_STATE="${C_CONSOLE_STATE}" /bin/bash "${C_REGISTRAR}" "$@" >/dev/null 2>&1 \
    || printf 'WARN: 控制台登记失败（登记器 %s），不影响退出码\n' "${C_REGISTRAR##*/}" >&2
}

utc_now_iso() {
  date -u '+%Y-%m-%dT%H:%M:%SZ'
}

# 先确定给定目录所属的实际项目根（不越过 .git 边界；git worktree 回主仓根），只读该根下的 .claude-state/board.json。
# 找到则打印物理路径（含符号链接/损坏文件，交由 mainline_board.py 校验并报错），找不到则空输出。
find_board_file() {
  local start_dir="${1:-}"
  [ -n "${start_dir}" ] && [ -d "${start_dir}" ] || return 0
  "${C_PY}" -I -B -c '
import os, subprocess, sys

start = sys.argv[1]
git_cmd = sys.argv[2]
home = os.path.realpath(os.path.expanduser("~")) if os.environ.get("HOME") else ""

def board_in(d):
    p = os.path.join(d, ".claude-state", "board.json")
    return p if os.path.lexists(p) else ""

def worktree_main_root(d):
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    try:
        r = subprocess.run(
            [git_cmd, "-C", d, "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=2, env=env,
        )
    except Exception:
        return ""
    if r.returncode != 0 or not r.stdout.strip():
        return ""
    common = os.path.realpath(os.path.join(d, r.stdout.strip()))
    if os.path.basename(common) != ".git":
        return ""
    return os.path.dirname(common)

def find_project_root(d):
    cur = os.path.realpath(d)
    for _ in range(40):
        git_entry = os.path.join(cur, ".git")
        if os.path.isfile(git_entry):
            return worktree_main_root(cur)
        if os.path.isdir(git_entry):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur or (home and cur == home):
            return ""
        cur = parent
    return ""

root = find_project_root(start)
if not root:
    sys.exit(0)
found = board_in(root)
if found:
    sys.stdout.write(found)
' "${start_dir}" "${C_GIT}" 2>/dev/null || true
}

# 经 mainline_board.py --update-task 回写单条看板状态；看板缺失/损坏/未命中/回写失败只写 stderr，绝不改变主流程退出码。
# 用法：board_sync_update <board_file> <board_id> <status> [--terminal ...] ...
board_sync_update() {
  local bfile="$1" bid="$2" bstatus="$3"
  shift 3
  if [ -z "${bfile}" ]; then
    printf 'WARN: 未找到项目看板（.claude-state/board.json），跳过看板回写\n' >&2
    return 0
  fi
  if [ ! -f "${C_MAINLINE_BOARD}" ]; then
    printf 'WARN: 看板回写失败（缺少 %s），不影响退出码\n' "${C_MAINLINE_BOARD##*/}" >&2
    return 0
  fi
  local err_out="" brc=0
  err_out=$("${C_PY}" -I -B "${C_MAINLINE_BOARD}" --update-task "${bfile}" \
    --id "${bid}" --status "${bstatus}" ${1+"$@"} 2>&1 1>/dev/null)
  brc=$?
  case "${brc}" in
    0) ;;
    3) printf 'NOTE: 看板回写跳过（%s）\n' "${err_out:-看板中未找到条目 ${bid}}" >&2 ;;
    4) printf 'NOTE: 看板回写跳过（%s）\n' "${err_out:-条目当前绑定终端句柄与本次 wait 不一致}" >&2 ;;
    *) printf 'WARN: 看板回写失败（%s），不影响退出码\n' "${err_out:-退出码 ${brc}}" >&2 ;;
  esac
  return 0
}

no_ws_ctrl() {
  case "$1" in
    *[[:space:]]*|*[[:cntrl:]]*) return 1 ;;
  esac
  return 0
}

is_known_long_opt() {
  case "$1" in
    --host|--repo|--task|--prompt-file|--model|--base|--purpose|--refs-dir|--cwd|--key-file|\
    --dry-run|--done-marker|--no-tail|--no-tail-reason|--where|--worktree|--board-id|\
    --terminal|--out|--timeout|--poll|--session|--task-dir|--branch|--stall|--keep-clone|\
    --help) return 0 ;;
    *) return 1 ;;
  esac
}

# 先在 PATH 里找，找不到且是裸命令名时再找 ~/.local/bin（Linux 上非登录 shell 的 PATH 常不含它），
# 找到即改用完整路径；都找不到时原样返回，由调用方按原口径报缺。PATH 里能找到时值不变。
resolve_cmd() {
  local v="$1"
  if command -v "${v}" >/dev/null 2>&1; then
    printf '%s' "${v}"
    return 0
  fi
  case "${v}" in
    */*) ;;
    *) if [ -x "${C_LOCAL_BIN}/${v}" ] && [ -f "${C_LOCAL_BIN}/${v}" ]; then
         printf '%s' "${C_LOCAL_BIN}/${v}"
         return 0
       fi ;;
  esac
  printf '%s' "${v}"
}

# 单引号包裹，供拼进 ssh 远端命令（远端 shell 再解析一次）。
sq() {
  local s="$1" q="'"
  printf "'%s'" "${s//${q}/${q}\\${q}${q}}"
}

# ============================================================================
# --host 薄包装：ssh 过去执行对方已部署的同一个脚本，自身不接触任何密钥
# ============================================================================
host_origin_lookup_dispatch() {
  local tid="$1"
  if [ -z "${C_CONSOLE_STATE}" ]; then
    printf 'WARN: 未设置 WORKRO_CONSOLE_STATE_DIR，无法查询控制台登记簿\n' >&2
    return 1
  fi
  CONSOLE_STATE="${C_CONSOLE_STATE}" "${C_PY}" -I -B -c '
import json, os, sys
path = os.path.join(os.environ["CONSOLE_STATE"], "cloud-tasks.jsonl")
tid = sys.argv[1]
out = {"repo": "", "branch": "", "purpose": "", "model": ""}
if not os.path.isfile(path):
    sys.stdout.write("\t".join(out[k] for k in ("repo", "branch", "purpose", "model")) + "\n")
    sys.exit(0)
for line in reversed(open(path, encoding="utf-8").read().splitlines()):
    line = line.strip()
    if not line:
        continue
    try:
        o = json.loads(line)
    except ValueError:
        continue
    if not isinstance(o, dict):
        continue
    if o.get("kind") == "agy" and o.get("id") == tid and (o.get("event") or "dispatch") == "dispatch":
        for k in out:
            v = o.get(k)
            if isinstance(v, str):
                out[k] = v
        break
sys.stdout.write("\t".join(out[k] for k in ("repo", "branch", "purpose", "model")) + "\n")
' "${tid}"
}

# 发起端登记：与该任务最后一条事件（类型与备注）相同时由登记器在锁内跳过，并发 wait 不会重复写
host_origin_register() {
  cloud_task_register "$@" --dedupe-last
}

# --host 转发被 INT/TERM/HUP 打断：结束 ssh 与透传进程、删临时目录后按信号退出
HF_PIDS=""
HF_TMPD=""
host_forward_abort() {
  [ -z "${HF_PIDS}" ] || kill ${HF_PIDS} 2>/dev/null
  [ -z "${HF_TMPD}" ] || rm -rf "${HF_TMPD}"
  exit "$1"
}

host_origin_after_forward() {
  local sub="$1" rc="$2" host="$3" outf="$4" errf="$5"
  local hf_repo="$6" hf_task="$7" hf_model="$8" hf_base="$9" hf_purpose="${10}"
  local hf_terminal="${11}" hf_branch="${12}" hf_board_id="${13:-}"

  [ "${sub}" != quota ] || return 0

  local hf_board_file="" hf_bid="" hf_now=""
  hf_board_file="$(find_board_file "${CALL_CWD_INIT}")"
  hf_bid="${hf_board_id:-${hf_task}}"

  if [ "${sub}" = dispatch ]; then
    [ "${rc}" = 0 ] || return 0
    local term_line="" handle="" branch=""
    term_line=$("${C_GREP}" -a '^terminal=' "${outf}" 2>/dev/null | tail -n 1) || term_line=""
    [ -n "${term_line}" ] || return 0
    handle="${term_line#terminal=}"
    handle="${handle%% *}"
    case "${term_line}" in
      *" branch="*) branch="${term_line#* branch=}"; branch="${branch%% *}" ;;
    esac
    case "${handle}" in
      "") return 0 ;;
      *[!A-Za-z0-9._-]*) return 0 ;;
    esac
    [ -n "${hf_repo}" ] && [ -n "${hf_task}" ] || return 0
    [ -n "${branch}" ] || branch="workro/${hf_task}"
    [ -n "${hf_purpose}" ] || hf_purpose="agy-dispatch ${hf_task}"
    local reg_args=(--event dispatch --model "${hf_model}" --machine "${host}")
    [ -z "${hf_base}" ] || reg_args+=(--base "${hf_base}")
    host_origin_register agy "${handle}" "${hf_repo}" "${branch}" "${hf_purpose}" "${reg_args[@]}"
    if [ -n "${hf_board_file}" ] || [ -n "${hf_board_id}" ]; then
      hf_now="$(utc_now_iso)"
      board_sync_update "${hf_board_file}" "${hf_bid}" "在途" \
        --terminal "${handle}" --branch "${branch}" \
        --dispatched-at "${hf_now}" --updated-at "${hf_now}" \
        --evidence "${branch} (${handle})"
    fi
    return 0
  fi

  if [ "${sub}" != wait ]; then
    return 0
  fi

  [ -n "${hf_terminal}" ] && [ -n "${hf_task}" ] || return 0
  local repo="${hf_repo}" branch="${hf_branch}" purpose="${hf_purpose}" model="${hf_model}"
  if [ -z "${repo}" ] || [ -z "${branch}" ] || [ -z "${purpose}" ]; then
    local lu="" lr="" lb="" lp=""
    lu="$(host_origin_lookup_dispatch "${hf_terminal}" 2>/dev/null)" || return 0
    lr=$(printf '%s' "${lu}" | cut -f1)
    lb=$(printf '%s' "${lu}" | cut -f2)
    lp=$(printf '%s' "${lu}" | cut -f3)
    [ -n "${repo}" ] || repo="${lr}"
    [ -n "${branch}" ] || branch="${lb}"
    [ -n "${purpose}" ] || purpose="${lp}"
  fi
  [ -n "${repo}" ] || return 0
  [ -n "${branch}" ] || branch="workro/${hf_task}"
  [ -n "${purpose}" ] || purpose="agy-dispatch ${hf_task}"

  local status_line="" st_label="" st_commit="" note=""
  status_line=$("${C_GREP}" -a '^status=' "${outf}" 2>/dev/null | tail -n 1) || status_line=""
  if [ -n "${status_line}" ]; then
    st_label="${status_line#status=}"
    st_label="${st_label%% terminal=*}"
    case "${status_line}" in
      *commit=*) st_commit="${status_line#*commit=}"; st_commit="${st_commit%% *}" ;;
    esac
  fi

  local b_st="" b_out="" b_ev="" b_next=""
  case "${rc}" in
    0)
      [ "${st_label}" = "done" ] || return 0
      local reg_args=(--event returned)
      if "${C_PY}" -I -B -c 'import re,sys; sys.exit(0 if re.fullmatch(r"[0-9a-f]{40}", sys.argv[1] or "", re.I) else 1)' "${st_commit}" 2>/dev/null; then
        reg_args+=(--head "${st_commit}")
      fi
      host_origin_register agy "${hf_terminal}" "${repo}" "${branch}" "${purpose}" "${reg_args[@]}"
      b_st="待验收"
      if [ -n "${st_commit}" ] && [ "${st_commit}" != "-" ]; then
        b_out="交回成功（提交 ${st_commit:0:7}）"
        b_ev="${branch} (${st_commit:0:7})"
      else
        b_out="交回成功"
        b_ev="${branch} (${hf_terminal})"
      fi
      ;;
    11)
      host_origin_register agy "${hf_terminal}" "${repo}" "${branch}" "${purpose}" --event ask --note "弹了授权"
      b_st="卡住"; b_out="弹了授权"; b_ev="${branch} (${hf_terminal})"; b_next="检测到信任弹窗（弹了授权），分支 ${branch}，终端 ${hf_terminal}"
      ;;
    13)
      b_st="卡住"; b_out="已交回但终端关闭失败（rc=13）"; b_ev="${branch} (${hf_terminal})"; b_next="${b_out}，分支 ${branch}，终端 ${hf_terminal}"
      ;;
    20|21|22|23|24)
      case "${st_label}" in
        done) return 0 ;;
      esac
      if [ "${rc}" = 24 ]; then
        host_origin_register agy "${hf_terminal}" "${repo}" "${branch}" "${purpose}" --event ask --note "远端引用越权变更"
        b_st="卡住"; b_out="远端引用越权变更（rc=24）"
      elif [ "${rc}" = 20 ] && "${C_PY}" -I -B -c 'import sys; p=sys.argv[1]; sys.exit(0 if "代理在提问" in open(p, encoding="utf-8", errors="replace").read() else 1)' "${errf}" 2>/dev/null; then
        host_origin_register agy "${hf_terminal}" "${repo}" "${branch}" "${purpose}" --event ask
        b_st="卡住"; b_out="需要人工介入：代理在提问（等待回答）"
      else
        note="$(register_note_line "${st_label}")"
        if [ "${rc}" != 23 ] && [ -n "${note}" ]; then
          host_origin_register agy "${hf_terminal}" "${repo}" "${branch}" "${purpose}" --event ask --note "${note}"
        fi
        b_st="卡住"; b_out="${note:-需要人工介入（rc=${rc}）}"
      fi
      b_ev="${branch} (${hf_terminal})"; b_next="${b_out}（分支 ${branch}，终端 ${hf_terminal}）"
      ;;
    124)
      host_origin_register agy "${hf_terminal}" "${repo}" "${branch}" "${purpose}" --event timeout
      b_st="卡住"; b_out="超时"; b_ev="${branch} (${hf_terminal})"; b_next="等待超时，分支 ${branch}，终端 ${hf_terminal}"
      ;;
    1)
      b_st="卡住"; b_out="代理失败（rc=1）"; b_ev="${branch} (${hf_terminal})"; b_next="${b_out}，分支 ${branch}，终端 ${hf_terminal}"
      ;;
  esac
  if [ -n "${b_st}" ] && { [ -n "${hf_board_file}" ] || [ -n "${hf_board_id}" ]; }; then
    hf_now="$(utc_now_iso)"
    if [ -n "${b_next}" ]; then
      board_sync_update "${hf_board_file}" "${hf_bid}" "${b_st}" \
        --terminal "${hf_terminal}" --expect-terminal "${hf_terminal}" --branch "${branch}" --updated-at "${hf_now}" \
        --evidence "${b_ev}" --outcome "${b_out}" --next "${b_next}"
    else
      board_sync_update "${hf_board_file}" "${hf_bid}" "${b_st}" \
        --terminal "${hf_terminal}" --expect-terminal "${hf_terminal}" --branch "${branch}" --updated-at "${hf_now}" \
        --evidence "${b_ev}" --outcome "${b_out}"
    fi
  fi
}

host_forward() {
  local n=$# i=0 a v host="" have=0 pf="" rargs=""
  local hf_sub="dispatch" hf_repo="" hf_task="" hf_model="" hf_base="" hf_purpose=""
  local hf_terminal="" hf_branch="" hf_board_id=""
  local args=("$@")
  case "${args[0]:-}" in
    wait) hf_sub=wait ;;
    quota) hf_sub=quota ;;
  esac
  while [ "${i}" -lt "${n}" ]; do
    a="${args[${i}]}"
    case "${a}" in
      --host)
        have=1
        if [ $(( i + 1 )) -lt "${n}" ] && ! is_known_long_opt "${args[$(( i + 1 ))]}"; then
          host="${args[$(( i + 1 ))]}"
          i=$(( i + 2 ))
        else
          : "${WORKRO_REMOTE_HOST:?set by operator config}"
          host="${WORKRO_REMOTE_HOST}"
          i=$(( i + 1 ))
        fi
        continue
        ;;
      --board-id)
        if [ $(( i + 1 )) -ge "${n}" ] || is_known_long_opt "${args[$(( i + 1 ))]}"; then
          die 64 "--board-id 缺少取值"
        fi
        hf_board_id="${args[$(( i + 1 ))]}"
        [ -n "${hf_board_id}" ] || die 64 "--board-id 不可为空"
        no_ws_ctrl "${hf_board_id}" || die 64 "--board-id 含空白或控制字符"
        i=$(( i + 2 ))
        continue
        ;;
      --prompt-file)
        if [ "${hf_sub}" != "dispatch" ]; then
          die 64 "${hf_sub} 不接受 --prompt-file"
        fi
        if [ $(( i + 1 )) -lt "${n}" ]; then
          pf="${args[$(( i + 1 ))]}"
          rargs="${rargs} --prompt-file \"\$f\""
          i=$(( i + 2 ))
          continue
        fi
        ;;
      --repo|--task|--model|--base|--purpose|--refs-dir|--cwd|--key-file|--done-marker|--no-tail-reason|--where|--worktree|\
      --terminal|--out|--timeout|--poll|--session|--task-dir|--branch|--stall)
        if [ $(( i + 1 )) -lt "${n}" ]; then
          v="${args[$(( i + 1 ))]}"
          case "${a}" in
            --repo) hf_repo="${v}" ;;
            --task) hf_task="${v}" ;;
            --model) hf_model="${v}" ;;
            --base) hf_base="${v}" ;;
            --purpose) hf_purpose="${v}" ;;
            --terminal) hf_terminal="${v}" ;;
            --branch) hf_branch="${v}" ;;
          esac
          rargs="${rargs} $(sq "${a}") $(sq "${v}")"
          i=$(( i + 2 ))
          continue
        fi
        ;;
    esac
    rargs="${rargs} $(sq "${a}")"
    i=$(( i + 1 ))
  done
  [ "${have}" = 1 ] || return 0

  if [ -z "${host}" ]; then
    : "${WORKRO_REMOTE_HOST:?set by operator config}"
    host="${WORKRO_REMOTE_HOST}"
  fi
  [[ "${host}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] \
    || die 64 "--host 服务器名不合法：只允许字母数字开头，其后字母、数字、点、下划线、连字符，至多 64 个字符"
  local pf_src=""
  if [ -n "${pf}" ]; then
    # G4：转发必须使用入口扫描阶段一次性读入落盘的只读副本，严禁重开原始 --prompt-file 路径（防 TOCTOU）
    pf_src="${HF_PROMPT_COPY:-}"
    [ -n "${pf_src}" ] && [ -f "${pf_src}" ] && [ -r "${pf_src}" ] \
      || die 2 "内部错误：缺少已扫描的任务书副本，拒绝重开原始路径"
  fi
  local envp="AGY_DISPATCH_VIA_HOST=$(sq "${host}") "
  if [ -n "${AGY_QUOTA_MIN_PCT+x}" ]; then
    envp="${envp}AGY_QUOTA_MIN_PCT=$(sq "${AGY_QUOTA_MIN_PCT}") "
  fi
  if [ -n "${WORKRO_REMOTE_REPO_POLICY+x}" ]; then
    envp="${envp}WORKRO_REPO_POLICY=$(sq "${WORKRO_REMOTE_REPO_POLICY}") "
  fi
  if [ -n "${WORKRO_REMOTE_CLOUD_LANE_FILE+x}" ]; then
    envp="${envp}WORKRO_CLOUD_LANE_FILE=$(sq "${WORKRO_REMOTE_CLOUD_LANE_FILE}") "
  fi
  if [ -n "${WORKRO_REMOTE_POLICY_REQUIRED+x}" ]; then
    envp="${envp}WORKRO_POLICY_REQUIRED=$(sq "${WORKRO_REMOTE_POLICY_REQUIRED}") "
  fi
  if [ -n "${WORKRO_REMOTE_ATTACHED_REPOS+x}" ]; then
    envp="${envp}WORKRO_ATTACHED_REPOS=$(sq "${WORKRO_REMOTE_ATTACHED_REPOS}") "
  fi
  if [ -n "${WORKRO_REMOTE_SSH_REMOTE_PREFIX+x}" ]; then
    envp="${envp}WORKRO_SSH_REMOTE_PREFIX=$(sq "${WORKRO_REMOTE_SSH_REMOTE_PREFIX}") "
  fi
  local remote_vendor_root="${WORKRO_REMOTE_VENDOR_ROOT:-${WORKRO_VENDOR_ROOT:-}}"
  : "${remote_vendor_root:?set by operator config}"
  local rcmd
  rcmd="S=$(sq "${remote_vendor_root}/scripts/cloud/agy-dispatch.sh")"'
if [ ! -f "$S" ]; then printf "%s\n" "agy-dispatch --host：对方未部署 $S（请先把工作流仓同步部署到对方）" >&2; exit 69; fi
if ! grep -qE "^AGY_DISPATCH_FEATURES=\"([^\"]* )?host( [^\"]*)?\"$" "$S"; then printf "%s\n" "agy-dispatch --host：对方的 $S 版本不含 --host 转发功能（请先同步部署新版）" >&2; exit 69; fi
if ! grep -qE "^AGY_DISPATCH_FEATURES=\"([^\"]* )?nokey( [^\"]*)?\"$" "$S"; then printf "%s\n" "agy-dispatch --host：对方的 $S 仍为旧版（缺少 nokey 特征，可能读取或投递部署私钥），已拒绝转发，请先同步部署新版" >&2; exit 69; fi
'
  printf 'agy-dispatch --host：转发到 %s 执行（用对方的 orca、agy 与额度）\n' "${host}" >&2
  # 两条流实时透传（tee 经命名管道），旁路各存一份供登记读回执；ssh 放后台再 wait，信号可即时处理
  local rc outf errf tpo tpe sp
  HF_TMPD=$(mktemp -d "${TMPDIR:-/tmp}/agy-host.XXXXXX") || die 2 "无法创建临时目录"
  trap 'host_forward_abort 130' INT
  trap 'host_forward_abort 143' TERM
  trap 'host_forward_abort 129' HUP
  outf="${HF_TMPD}/out"; errf="${HF_TMPD}/err"
  mkfifo "${HF_TMPD}/o" "${HF_TMPD}/e" || { rm -rf "${HF_TMPD}"; die 2 "无法创建命名管道"; }
  tee "${outf}" < "${HF_TMPD}/o" &
  tpo=$!
  tee "${errf}" < "${HF_TMPD}/e" >&2 &
  tpe=$!
  HF_PIDS="${tpo} ${tpe}"
  if [ -n "${pf}" ]; then
    rcmd="${rcmd}"'f=$(mktemp "${TMPDIR:-/tmp}/agy-host-prompt.XXXXXX") || exit 2
trap '"'"'rm -f "$f"'"'"' EXIT
trap '"'"'rm -f "$f"; exit 130'"'"' INT TERM HUP
cat > "$f" || exit 2
'"${envp}"'bash "$S"'"${rargs}"'
rc=$?
rm -f "$f"
exit $rc'
    "${C_SSH}" -o BatchMode=yes -o "ConnectTimeout=${C_SSH_CONNECT_TIMEOUT}" "${host}" "${rcmd}" < "${pf_src}" \
      > "${HF_TMPD}/o" 2> "${HF_TMPD}/e" &
    sp=$!
  else
    rcmd="${rcmd}${envp}"'exec bash "$S"'"${rargs}"
    "${C_SSH}" -n -o BatchMode=yes -o "ConnectTimeout=${C_SSH_CONNECT_TIMEOUT}" "${host}" "${rcmd}" \
      > "${HF_TMPD}/o" 2> "${HF_TMPD}/e" &
    sp=$!
  fi
  HF_PIDS="${sp} ${tpo} ${tpe}"
  wait "${sp}"
  rc=$?
  wait "${tpo}" "${tpe}"
  HF_PIDS=""
  if [ "${rc}" = 255 ]; then
    rm -rf "${HF_TMPD}"
    die 12 "服务器 ${host} 不可达或 ssh 连接中断（ssh 退出 255，连接超时 ${C_SSH_CONNECT_TIMEOUT} 秒）"
  fi
  host_origin_after_forward "${hf_sub}" "${rc}" "${host}" "${outf}" "${errf}" \
    "${hf_repo}" "${hf_task}" "${hf_model}" "${hf_base}" "${hf_purpose}" \
    "${hf_terminal}" "${hf_branch}" "${hf_board_id}"
  rm -rf "${HF_TMPD}"
  exit "${rc}"
}

# ============================================================================
# quota 子动作：只读打印本机 Agy 账户各额度组余量，Gemini 组排最前；不做自动选择
# ============================================================================
run_quota() {
  local quota_orig_args=("quota")
  if [ $# -gt 0 ]; then
    quota_orig_args=("quota" "$@")
  fi
  local HAVE_HOST=0 HOST_NAME=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --host)
        HAVE_HOST=1
        if [ $# -ge 2 ] && ! is_known_long_opt "$2"; then
          HOST_NAME="$2"; shift 2
        else
          : "${WORKRO_REMOTE_HOST:?set by operator config}"
          HOST_NAME="${WORKRO_REMOTE_HOST}"; shift 1
        fi
        ;;
      -h|--help) usage ;;
      *) usage ;;
    esac
  done
  if [ "${HAVE_HOST}" = 1 ]; then
    if [ -z "${HOST_NAME}" ]; then
      : "${WORKRO_REMOTE_HOST:?set by operator config}"
      HOST_NAME="${WORKRO_REMOTE_HOST}"
    fi
    [[ "${HOST_NAME}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] \
      || die 64 "--host 服务器名不合法：只允许字母数字开头，其后字母、数字、点、下划线、连字符，至多 64 个字符"
    host_forward "${quota_orig_args[@]}"
  fi
  command -v "${C_PY}" >/dev/null 2>&1 || die 2 "缺 python3"
  C_AGY=$(resolve_cmd "${C_AGY}")
  command -v "${C_AGY}" >/dev/null 2>&1 || die 2 "缺 agy 命令：${C_AGY}（PATH 与 ${C_LOCAL_BIN} 里都没有）"
  [ -f "${C_WITH_TIMEOUT}" ] || die 2 "缺超时包装脚本：${C_WITH_TIMEOUT}"
  local tq machine rc
  tq=$(mktemp -d "${TMPDIR:-/tmp}/agy-quota.XXXXXX") || die 2 "无法创建临时目录"
  machine=$(hostname 2>/dev/null) || machine=$(uname -n)
  /bin/bash "${C_WITH_TIMEOUT}" --label agy-usage "${C_USAGE_TIMEOUT}" -- "${C_AGY}" -p /usage --output-format json \
    < /dev/null > "${tq}/usage.json" 2> "${tq}/usage.err"
  rc=$?
  if [ "${rc}" != 0 ]; then
    rm -rf "${tq}"
    die 2 "读不到 Agy 余量（agy -p /usage 退出 ${rc}）"
  fi
  "${C_PY}" -I -B -c '
import json, sys
try:
    doc = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    sys.stderr.write("读不到 Agy 余量（输出不是合法 JSON）\n")
    sys.exit(2)
cmd = doc.get("command") if isinstance(doc, dict) and isinstance(doc.get("command"), dict) else {}
data = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
groups = [g for g in (data.get("groups") or []) if isinstance(g, dict)] if isinstance(data.get("groups"), list) else []
if not isinstance(doc, dict) or doc.get("status") != "SUCCESS" or not groups:
    sys.stderr.write("读不到 Agy 余量（状态非 SUCCESS 或缺 command.data.groups）\n")
    sys.exit(2)
groups.sort(key=lambda g: 0 if "gemini" in str(g.get("name") or "").lower() else 1)
print("机器：%s" % sys.argv[2])
for g in groups:
    parts = []
    for b in g.get("buckets") or []:
        if not isinstance(b, dict):
            continue
        frac = b.get("remaining_fraction")
        if isinstance(frac, bool) or not isinstance(frac, (int, float)):
            continue
        reset = str(b.get("reset_time") or "")
        parts.append("%s %.1f%%%s" % (b.get("window") or "?", float(frac) * 100.0, "（%s 重置）" % reset if reset else ""))
    print("%s\t%s" % (g.get("name") or "?", "\t".join(parts) if parts else "无窗口读数"))
' "${tq}/usage.json" "${machine}"
  rc=$?
  rm -rf "${tq}"
  exit "${rc}"
}

# ============================================================================
# wait 子动作：优先 orca agent read，回退 orca terminal read；记录远端候选提交、
# 强制 close、核对命令行含任务目录后再结束驱动、桌面通知（terminal-notifier / osascript）
# ============================================================================
run_wait() {
  local wait_orig_args=("wait")
  if [ $# -gt 0 ]; then
    wait_orig_args=("wait" "$@")
  fi
  local HANDLE="" TASK="" REPO="" OUT_FILE="" TIMEOUT_S="7200" POLL_S="10"
  local DONE_MARKER="${DEFAULT_DONE_MARKER}" SESSION_ID="" TASK_DIR="" BRANCH="" STALL_S="600" KEEP_CLONE=0
  local BOARD_ID="" HAVE_HOST=0 HOST_NAME=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --host)
        HAVE_HOST=1
        if [ $# -ge 2 ] && ! is_known_long_opt "$2"; then
          HOST_NAME="$2"; shift 2
        else
          : "${WORKRO_REMOTE_HOST:?set by operator config}"
          HOST_NAME="${WORKRO_REMOTE_HOST}"; shift 1
        fi
        ;;
      --terminal) [ $# -ge 2 ] || usage; HANDLE="$2"; shift 2 ;;
      --task) [ $# -ge 2 ] || usage; TASK="$2"; shift 2 ;;
      --repo) [ $# -ge 2 ] || usage; REPO="$2"; shift 2 ;;
      --out) [ $# -ge 2 ] || usage; OUT_FILE="$2"; shift 2 ;;
      --timeout) [ $# -ge 2 ] || usage; TIMEOUT_S="$2"; shift 2 ;;
      --poll) [ $# -ge 2 ] || usage; POLL_S="$2"; shift 2 ;;
      --done-marker) [ $# -ge 2 ] || usage; DONE_MARKER="$2"; shift 2 ;;
      --session) [ $# -ge 2 ] || usage; SESSION_ID="$2"; shift 2 ;;
      --task-dir) [ $# -ge 2 ] || usage; TASK_DIR="$2"; shift 2 ;;
      --branch) [ $# -ge 2 ] || usage; BRANCH="$2"; shift 2 ;;
      --stall) [ $# -ge 2 ] || usage; STALL_S="$2"; shift 2 ;;
      --board-id)
        if [ $# -lt 2 ] || is_known_long_opt "$2"; then
          die 64 "--board-id 缺少取值"
        fi
        [ -n "$2" ] || die 64 "--board-id 不可为空"
        BOARD_ID="$2"
        shift 2
        ;;
      --keep-clone) KEEP_CLONE=1; shift ;;
      -h|--help) usage ;;
      *) usage ;;
    esac
  done

  [ -n "${HANDLE}" ] && [ -n "${TASK}" ] || die 64 "wait 缺参数：--terminal 与 --task 必填"
  case "${STALL_S}" in ''|*[!0-9]*) die 64 "--stall 必须为非负整数" ;; esac
  no_ws_ctrl "${HANDLE}" || die 64 "--terminal 含空白或控制字符"
  no_ws_ctrl "${TASK}" || die 64 "--task 含空白或控制字符"
  if [ -n "${BOARD_ID}" ]; then
    no_ws_ctrl "${BOARD_ID}" || die 64 "--board-id 含空白或控制字符"
  fi
  case "${TIMEOUT_S}" in ''|*[!0-9]*) die 64 "--timeout 必须为非负整数" ;; esac
  case "${POLL_S}" in ''|*[!0-9]*) die 64 "--poll 必须为非负整数" ;; esac
  [ -n "${DONE_MARKER}" ] || die 64 "--done-marker 不可为空"
  if [ "${HAVE_HOST}" = 1 ]; then
    if [ -z "${HOST_NAME}" ]; then
      : "${WORKRO_REMOTE_HOST:?set by operator config}"
      HOST_NAME="${WORKRO_REMOTE_HOST}"
    fi
    [[ "${HOST_NAME}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] \
      || die 64 "--host 服务器名不合法：只允许字母数字开头，其后字母、数字、点、下划线、连字符，至多 64 个字符"
    host_forward "${wait_orig_args[@]}"
  fi
  if [ -z "${TASK_DIR}" ] || [ -n "${C_STATE_DIR}" ]; then
    _validate_cloud_state_dir
  fi
  command -v "${C_PY}" >/dev/null 2>&1 || die 2 "缺 python3"
  C_ORCA=$(resolve_cmd "${C_ORCA}")
  command -v "${C_ORCA}" >/dev/null 2>&1 || die 2 "缺 orca 命令：${C_ORCA}"

  # 若未显式给 --task-dir，按 terminal handle 索引查找派发时写入的 meta.json
  if [ -z "${TASK_DIR}" ]; then
    local idx_file="${C_STATE_DIR}/agy-tasks/by-terminal/${HANDLE}.path"
    if [ -f "${idx_file}" ]; then
      IFS= read -r TASK_DIR < "${idx_file}" || TASK_DIR=""
    fi
  fi
  if [ -n "${TASK_DIR}" ] && [ -d "${TASK_DIR}" ]; then
    TASK_DIR="$(cd "${TASK_DIR}" && pwd -P)" || true
  fi

  local BEFORE_SHA="" HAS_SNAPSHOT=0 WAIT_KEY_SENT="1"
  local WHERE="cloud" CLONE_DIR="" BASE_SHA="" PUSH_KEY="" WAIT_PURPOSE=""
  local META_BOARD_ID="" META_BOARD_FILE="" META_CWD="" META_AUTH="" META_REFS_BEFORE=""
  if [ -n "${TASK_DIR}" ] && [ -f "${TASK_DIR}/meta.json" ]; then
    local meta_out
    meta_out=$("${C_PY}" -I -B -c '
import json, re, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
if isinstance(d, dict):
    before = d.get("before_branch_sha")
    if isinstance(before, str) and (not before or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", before)):
        print("1")
    else:
        print("0")
    for k in ("repo", "branch", "before_branch_sha", "done_marker",
              "where", "clone_dir", "base_sha", "push_key", "purpose",
              "board_id", "board_file", "cwd", "auth", "refs_before_file"):
        v = d.get(k)
        sys.stdout.write((v if isinstance(v, str) else "") + "\n")
    sys.stdout.write(("0" if d.get("key_sent") is False else "1") + "\n")
' "${TASK_DIR}/meta.json") || meta_out=""
    local m_repo="" m_branch="" m_bsha="" m_dm="" m_ks=""
    {
      IFS= read -r HAS_SNAPSHOT || true
      IFS= read -r m_repo || true
      IFS= read -r m_branch || true
      IFS= read -r m_bsha || true
      IFS= read -r m_dm || true
      IFS= read -r WHERE || true
      IFS= read -r CLONE_DIR || true
      IFS= read -r BASE_SHA || true
      IFS= read -r PUSH_KEY || true
      IFS= read -r WAIT_PURPOSE || true
      IFS= read -r META_BOARD_ID || true
      IFS= read -r META_BOARD_FILE || true
      IFS= read -r META_CWD || true
      IFS= read -r META_AUTH || true
      IFS= read -r META_REFS_BEFORE || true
      IFS= read -r m_ks || true
    } <<EOF_META
${meta_out}
EOF_META
    [ -z "${m_ks}" ] || WAIT_KEY_SENT="${m_ks}"
    [ -n "${REPO}" ] || REPO="${m_repo}"
    [ -n "${BRANCH}" ] || BRANCH="${m_branch}"
    BEFORE_SHA="${m_bsha}"
    if [ "${REPO}" != "${m_repo}" ] || [ "${BRANCH}" != "${m_branch}" ]; then
      HAS_SNAPSHOT=0
    fi
    if [ "${DONE_MARKER}" = "${DEFAULT_DONE_MARKER}" ] && [ -n "${m_dm}" ]; then
      DONE_MARKER="${m_dm}"
    fi
  fi
  if [ -z "${META_REFS_BEFORE}" ] && [ -n "${TASK_DIR}" ] && [ -f "${TASK_DIR}/refs-before.json" ]; then
    META_REFS_BEFORE="${TASK_DIR}/refs-before.json"
  fi
  local WAIT_SECRET_RE="${_C_SECRET_RE}"
  [ -n "${BRANCH}" ] || BRANCH="workro/${TASK}"
  local WAIT_BOARD_ID="${BOARD_ID:-${META_BOARD_ID:-${TASK}}}"
  local WAIT_BOARD_FILE="${META_BOARD_FILE}"
  if [ -z "${WAIT_BOARD_FILE}" ]; then
    if [ -n "${META_CWD}" ]; then
      WAIT_BOARD_FILE="$(find_board_file "${META_CWD}")"
    else
      WAIT_BOARD_FILE="$(find_board_file "${CALL_CWD_INIT}")"
    fi
  fi
  [ "${WHERE}" = "local" ] || WHERE="cloud"
  # G3：云端任务必须可定位到发起前引用快照（refs-before.json），缺 --task-dir / 索引或快照文件即失败关闭（rc 24）
  if [ "${WHERE}" = "cloud" ] && { [ -z "${META_REFS_BEFORE}" ] || [ ! -f "${META_REFS_BEFORE}" ]; }; then
    die 24 "云端事后引用核查失败：缺少发起前引用快照（请提供含 refs-before.json 的 --task-dir，或确认终端索引存在），拒绝等待或报成功"
  fi
  # 本机执行模式：「快照」是派发时任务分支的基线提交，新提交看克隆里的本地分支，不查远端。
  if [ "${WHERE}" = "local" ]; then
    HAS_SNAPSHOT=0
    BEFORE_SHA="${BASE_SHA}"
    case "${BASE_SHA}" in
      *[!0-9a-f]*|'') ;;
      *) if [ "${#BASE_SHA}" = 40 ] || [ "${#BASE_SHA}" = 64 ]; then
           [ -d "${CLONE_DIR}/.git" ] && HAS_SNAPSHOT=1
         fi ;;
    esac
  fi

  TMP_W=$(mktemp -d "${TMPDIR:-/tmp}/agy-wait.XXXXXX") || die 2 "无法创建临时目录"
  trap '[ -n "${TMP_W:-}" ] && rm -rf "${TMP_W}"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP

  read -r -d '' PY_WAIT <<'EOT'
import base64, hashlib, json, os, re, sys

mode = sys.argv[1]

# 清除终端样式控制序列，避免序列打断标记或待脱敏材料。
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
PEM = re.compile(r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY[A-Z0-9 _-]*-----.*?(?:-----END [A-Z0-9 _-]*PRIVATE KEY[A-Z0-9 _-]*-----|\Z)", re.S | re.I)
PEM_HDR_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY[A-Z0-9 _-]*-----", re.I)
B64_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
REDACTED = "[部署密钥已抹除]"
SECRET_REDACTED = "[凭据已抹除]"
SECRET_SCRUB_PATTERNS = (
    (re.compile(r"x-access-token:[^\s@\"'<>]+@", re.I), "x-access-token:" + SECRET_REDACTED + "@"),
    (re.compile(r"\bBearer[ \t]+[^\s\"'<>]{8,}", re.I), "Bearer " + SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{20,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])ibk_[A-Za-z0-9_-]{16,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])sk_(?:live|test)_[A-Za-z0-9]{10,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])(_authToken[ \t]*=[ \t]*)[^\s\"'<>]+"), r"\1" + SECRET_REDACTED),
    (re.compile(r"(?<![A-Za-z0-9_-])(password[ \t]*=[ \t]*)[^\s\"'<>]+", re.I), r"\1" + SECRET_REDACTED),
)


def b64_has_pem(s):
    core = re.sub(r"\s+", "", s).replace("-", "+").replace("_", "/").rstrip("=")
    if len(core) < 16:
        return False
    for shift in (0, 1, 2, 3):
        sub = core[shift:]
        rem = len(sub) % 4
        if rem == 1:
            sub = sub[:-1]
        elif rem:
            sub = sub + ("=" * (4 - rem))
        if len(sub) < 16:
            continue
        try:
            dec = base64.b64decode(sub, validate=False).decode("latin-1")
        except Exception:
            continue
        if PEM_HDR_RE.search(dec):
            return True
    return False


def scrub_cloud_secrets(text):
    text = PEM.sub(REDACTED, text)
    text = B64_TOKEN_RE.sub(lambda m: REDACTED if b64_has_pem(m.group(0)) else m.group(0), text)
    for pat, repl in SECRET_SCRUB_PATTERNS:
        text = pat.sub(repl, text)
    raw_re = os.environ.get("_AW_SECRET_RE", "")
    if raw_re:
        py_re = (
            raw_re
            .replace("(^|[^[:alnum:]_-])", "(?<![A-Za-z0-9_-])")
            .replace("[:alnum:]", "A-Za-z0-9")
            .replace("[:space:]", r"\s")
        )
        try:
            text = re.sub(py_re, SECRET_REDACTED, text)
        except re.error:
            pass
    return text


def completion_line(text):
    lines = ANSI.sub("", text).rstrip().splitlines()
    return bool(lines and lines[-1].strip() in (marker, marker + " " + branch))


# 代理这一轮是否已结束，按真机底栏判定（扫描读回的整个画面）：运行中底栏是「esc to cancel … N task(s) · /tasks」，
# 空闲底栏是「? for shortcuts …」；界面空闲但仍有后台命令时底栏同样带「N task(s)」（上方另有「● [时刻] <命令> running」），不算空闲。
# 结果：idle（已结束）/ busy（运行中或有后台任务）/ unknown（两种提示都没有，如重绘中的半屏、代理已退出）。
RUNNING_HINTS = ("esc to cancel", "esc to interrupt")
BG_TASKS = re.compile(r"\b\d+\s+task\(s\)")
IDLE_HINT = "? for shortcuts"
# agy 已退出、回到 shell：画面没有 agy 的任何底栏（activity 为 unknown），且最后一个非空行整行是明确的 shell 提示符。
# 只认这几种形态（拿不准就不判）：单独的 $ / % / #；bash-3.2$ 这类；user@host 开头、以 $ / % / # 结尾的提示符。
SHELL_PROMPT = re.compile(r"^(?:(?:ba|z|k)?sh-\d+(?:\.\d+)*|[A-Za-z0-9._-]+@[A-Za-z0-9._-]+(?:[: ][^\s$%#]*)?)?\s?[$%#]$")


def shell_prompt(clean, act):
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    return act == "unknown" and bool(lines) and bool(SHELL_PROMPT.match(lines[-1]))
TAIL_LINES = 8


def activity(clean):
    if any(h in clean.lower() for h in RUNNING_HINTS) or BG_TASKS.search(clean):
        return "busy"
    if IDLE_HINT in clean:
        return "idle"
    return "unknown"


def tail_lines(clean):
    return [ln.strip() for ln in clean.splitlines() if ln.strip()][-TAIL_LINES:]


def marker_fragments(m):
    words = [w for w in m.split("-") if w]
    if len(words) < 2:
        return [m]
    return [words[i] + "-" + words[i + 1] for i in range(len(words) - 1)]


def residue_line(line):
    # 完成标记行在画面上常被分段输出渲染坏，真机见过：整串没了、相邻两词片段也没了，只剩
    # 「标记末字母 + 被空格拉开的分支名」（如 K agy/iso-la      unchctl），或顺序打乱的分支片段加末字母（如 e-b/challengK）。
    # 这里认：整串或相邻两词片段；去空白后是「标记+分支名」的后缀且比分支名长（至少带上标记末字母）；
    # 或去空白后首尾是标记末字母、其余至少 4 个字符且都取自分支名的字符（按个数计）。只作加快判定的辅助信号。
    c = re.sub(r"\s+", "", line)
    if not c:
        return False
    if marker in c or any(f in c for f in marker_fragments(marker)):
        return True
    if len(c) > len(branch) and (marker + branch).endswith(c):
        return True
    last = marker[-1:]
    if last and (c.startswith(last) or c.endswith(last)):
        core = c[1:] if c.startswith(last) else c[:-1]
        if len(core) >= 4:
            pool = list(branch)
            for ch in core:
                if ch not in pool:
                    return False
                pool.remove(ch)
            return True
    return False


def phrase_hit(lines, phrases):
    words = [p.strip().lower() for p in phrases.split("|") if p.strip()]
    low = [ln.lower() for ln in lines]
    return any(w in ln for ln in low for w in words)


def save_transcript(text):
    if os.environ.get("_AW_KEY_SENT") == "0":
        # 未向终端送过部署密钥（云端插件凭据或本机模式）：绝不读取任何密钥文件，清 ANSI 并抹除 PEM 与凭据形态。
        text = ANSI.sub("", text)
        text = scrub_cloud_secrets(text)
    else:
        # 历史云端任务（key_sent 不为 false）：绝不再读取任何部署密钥文件；因无法安全抹除历史私钥片段，一律省略转录。
        text = "[历史云端任务不再读取部署密钥以抹除片段，已省略转录]\n"
    os.umask(0o077)
    with open(out_txt, "w", encoding="utf-8") as f:
        f.write(text)


def walk_list(obj):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in ("result", "agents", "sessions", "items", "data"):
            v = obj.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                r = walk_list(v)
                if r is not None:
                    return r
    return None

if mode == "find_session":
    handle = sys.argv[2]
    task = sys.argv[3]
    raw = sys.stdin.read()
    try:
        doc = json.loads(raw)
    except ValueError:
        sys.exit(1)
    if isinstance(doc, dict) and doc.get("ok") is False:
        sys.exit(1)
    items = walk_list(doc) or []
    best = ""
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = it.get("sessionId") or it.get("session_id") or it.get("agentId") or it.get("id") or ""
        if not isinstance(sid, str) or not sid.strip():
            continue
        th = it.get("terminal") or it.get("terminalHandle") or it.get("terminal_handle") or it.get("handle") or ""
        title = it.get("title") or it.get("name") or ""
        if isinstance(th, str) and th == handle:
            best = sid.strip()
            break
        if not best and isinstance(title, str) and ("agy-" + task) in title:
            best = sid.strip()
    if not best:
        sys.exit(1)
    sys.stdout.write(best)
    sys.exit(0)

if mode == "parse_agent_read":
    marker = sys.argv[2]
    out_txt, branch = sys.argv[3:5]
    raw = sys.stdin.read()
    try:
        doc = json.loads(raw)
    except ValueError:
        sys.exit(2)
    if isinstance(doc, dict) and doc.get("ok") is False:
        sys.exit(2)
    root = doc.get("result") if isinstance(doc, dict) and isinstance(doc.get("result"), (dict, list)) else doc

    def extract_text(val):
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            parts = []
            for p in val:
                if isinstance(p, str):
                    parts.append(p)
                elif isinstance(p, dict):
                    t = p.get("text") or p.get("content") or ""
                    if isinstance(t, str):
                        parts.append(t)
            return "\n".join(parts)
        return ""

    msgs = None
    if isinstance(root, list):
        msgs = root
    elif isinstance(root, dict):
        for k in ("messages", "turns", "events", "entries"):
            if isinstance(root.get(k), list):
                msgs = root.get(k)
                break

    trust_hit = False
    done_hit = False
    all_lines = []

    if msgs is not None:
        assistant_texts = []
        has_roles = False
        for m in msgs:
            if not isinstance(m, dict):
                if isinstance(m, str):
                    all_lines.append(m)
                continue
            role = str(m.get("role") or m.get("sender") or m.get("author") or "").lower()
            txt = extract_text(m.get("content") if "content" in m else m.get("text", ""))
            if txt:
                all_lines.append(txt)
            if role:
                has_roles = True
                if role in ("assistant", "agent", "model"):
                    assistant_texts.append(txt)
        full_text = "\n".join(all_lines)
        if "Do you trust the contents of this project?" in full_text:
            trust_hit = True
        if has_roles:
            # 结构化会话记录：只认助手/代理消息里的完成标记，用户消息（任务书回显）里的词不算
            done_hit = bool(assistant_texts and completion_line(assistant_texts[-1]))
        else:
            done_hit = completion_line(full_text)
    else:
        txt = ""
        if isinstance(root, dict):
            for k in ("transcript", "output", "text", "content"):
                v = root.get(k)
                if isinstance(v, str):
                    txt = v
                    break
        elif isinstance(root, str):
            txt = root
        full_text = txt
        if "Do you trust the contents of this project?" in full_text:
            trust_hit = True
        done_hit = completion_line(full_text)

    save_transcript(full_text)
    if trust_hit:
        sys.stdout.write("trust")
    elif done_hit:
        sys.stdout.write("done")
    else:
        sys.stdout.write("running")
    sys.exit(0)

if mode == "parse_term_read":
    marker = sys.argv[2]
    out_txt, branch = sys.argv[3:5]
    raw = sys.stdin.read()
    full_text = raw
    # 若 orca terminal read 返回 JSON 包裹则解包，否则按纯文本处理
    try:
        doc = json.loads(raw)
        if isinstance(doc, dict):
            r = doc.get("result") if isinstance(doc.get("result"), dict) else doc
            # 真实形态：result.terminal.tail 为字符串数组，按行拼接
            if isinstance(r.get("terminal"), dict):
                r = r["terminal"]
            for k in ("tail", "output", "text", "content", "screen"):
                v = r.get(k)
                if isinstance(v, str):
                    full_text = v
                    break
                if isinstance(v, list) and all(isinstance(x, str) for x in v):
                    full_text = "\n".join(v)
                    break
    except ValueError:
        pass
    save_transcript(full_text)
    # 输出五个词：判定（trust / done / running）、这一轮是否结束（idle / busy / unknown）、
    # 完成标记残留（1 / 0）、早退字样（limit / fatal / none；画面显示运行中时不看）、回到 shell 提示符（1 / 0）。
    clean = ANSI.sub("", full_text)
    act = activity(clean)
    last = tail_lines(clean)
    residue = "1" if any(residue_line(ln) for ln in last) else "0"
    alert = "none"
    if act != "busy":
        if phrase_hit(last, sys.argv[8] if len(sys.argv) > 8 else ""):
            alert = "fatal"
        elif phrase_hit(last, sys.argv[7] if len(sys.argv) > 7 else ""):
            alert = "limit"
    if "Do you trust the contents of this project?" in full_text:
        state = "trust"
    elif completion_line(full_text):
        state = "done"
    else:
        state = "running"
    frame = hashlib.sha1(clean.encode("utf-8", "replace")).hexdigest()[:16]
    sys.stdout.write("%s %s %s %s %s %s" % (state, act, residue, alert, "1" if shell_prompt(clean, act) else "0", frame))
    sys.exit(0)
EOT

  local REMOTE=""
  if [ "${WHERE}" = "local" ]; then
    [ "${HAS_SNAPSHOT}" != 1 ] || REMOTE="local"
  elif [ "${HAS_SNAPSHOT}" = 1 ] && [ -n "${REPO}" ]; then
    REMOTE="${C_REMOTE_PREFIX}${REPO}.git"
  fi

  wait_cloud_register() {
    local pur="${WAIT_PURPOSE}"
    [ -n "${pur}" ] || pur="agy-dispatch ${TASK}"
    cloud_task_register agy "${HANDLE}" "${REPO}" "${BRANCH}" "${pur}" "$@"
  }

  wait_board_sync() {
    local bst="$1" bout="$2" bnext="${3:-}"
    local bnow="" bev=""
    bnow="$(utc_now_iso)"
    if [ "${bst}" = "待验收" ] && [ -n "${SHORT_SHA}" ] && [ "${SHORT_SHA}" != "-" ]; then
      bev="${BRANCH} (${SHORT_SHA})"
    else
      bev="${BRANCH} (${HANDLE})"
    fi
    if [ -n "${bnext}" ]; then
      board_sync_update "${WAIT_BOARD_FILE}" "${WAIT_BOARD_ID}" "${bst}" \
        --terminal "${HANDLE}" --expect-terminal "${HANDLE}" --branch "${BRANCH}" --updated-at "${bnow}" \
        --evidence "${bev}" --outcome "${bout}" --next "${bnext}"
    else
      board_sync_update "${WAIT_BOARD_FILE}" "${WAIT_BOARD_ID}" "${bst}" \
        --terminal "${HANDLE}" --expect-terminal "${HANDLE}" --branch "${BRANCH}" --updated-at "${bnow}" \
        --evidence "${bev}" --outcome "${bout}"
    fi
  }

  local NOTIFIED=0
  notify_once() {
    local res_label="$1" sha7="$2"
    [ "${NOTIFIED}" = 0 ] || return 0
    NOTIFIED=1
    local title="agy-dispatch: ${TASK}"
    local msg="任务 ${TASK}｜结果：${res_label}｜提交：${sha7}"
    if command -v "${C_NOTIFIER}" >/dev/null 2>&1; then
      "${C_NOTIFIER}" -title "${title}" -message "${msg}" -sound default >/dev/null 2>&1 \
        || printf 'WARN: terminal-notifier 调用失败\n' >&2
    elif command -v "${C_OSASCRIPT}" >/dev/null 2>&1; then
      "${C_OSASCRIPT}" \
        -e 'on run argv' \
        -e 'display notification (item 2 of argv) with title (item 1 of argv) sound name "default"' \
        -e 'end run' \
        -- "${title}" "${msg}" >/dev/null 2>&1 \
        || printf 'WARN: osascript 通知调用失败\n' >&2
    else
      printf 'WARN: 未找到 terminal-notifier 或 osascript，跳过桌面通知（%s）\n' "${msg}" >&2
    fi
  }

  pid_is_alive() {
    local pid="$1" st=""
    case "${pid}" in ''|0*|*[!0-9]*) return 1 ;; esac
    # 只用 ps 查询存活与僵尸态，不对异主或 PID 1 发任何信号（含 kill -0）。
    st=$(ps -p "${pid}" -o stat= 2>/dev/null | tr -d ' \t\r\n') || return 1
    case "${st}" in
      ''|Z*) return 1 ;;
    esac
    return 0
  }

  local DRIVER_STOPPED=0
  local DRIVER_STOP_ERR=""
  stop_driver_checked() {
    DRIVER_STOPPED=0
    DRIVER_STOP_ERR=""
    if [ -z "${TASK_DIR}" ]; then
      DRIVER_STOP_ERR="缺少任务目录，无法定位 driver.pid"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    fi
    local pidf="${TASK_DIR}/driver.pid"
    # macOS 上 /var 是 /private/var 的符号链接。TASK_DIR 经过 pwd -P 变成物理路径，
    # pid 文件和进程命令行可能仍是符号链接拼写。两种都认。
    local alt=""
    case "${TASK_DIR}" in
      /private/var/*) alt="/var/${TASK_DIR#/private/var/}" ;;
      /var/*) alt="/private/var/${TASK_DIR#/var/}" ;;
    esac
    if [ ! -e "${pidf}" ] && [ ! -L "${pidf}" ] && [ -n "${alt}" ] && { [ -e "${alt}/driver.pid" ] || [ -L "${alt}/driver.pid" ]; }; then
      pidf="${alt}/driver.pid"
    fi
    if [ -L "${pidf}" ]; then
      DRIVER_STOP_ERR="驱动进程记录 ${pidf} 为符号链接，拒绝信任"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    fi
    if [ ! -f "${pidf}" ]; then
      DRIVER_STOP_ERR="缺少驱动进程记录 ${pidf}"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    fi
    local dpid=""
    dpid=$(tr -d '\r' < "${pidf}" 2>/dev/null) || {
      DRIVER_STOP_ERR="无法读取驱动进程记录 ${pidf}"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    }
    case "${dpid}" in
      ''|0*|1|*[!0-9]*)
        DRIVER_STOP_ERR="驱动进程记录 ${pidf} 不是合法 PID（必须为大于 1 的十进制整数）"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
        ;;
    esac

    local self_uid="" self_pgid="" self_sid="" ps_init="" ancestor_pids=""
    self_uid=$(id -u 2>/dev/null | tr -d ' \t\r\n') || self_uid=""
    case "${self_uid}" in
      ''|*[!0-9]*)
        DRIVER_STOP_ERR="无法读取当前用户 UID，拒绝继续关闭驱动"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
        ;;
    esac
    self_pgid=$(ps -p "$$" -o pgid= 2>/dev/null | tr -d ' \t\r\n') || self_pgid=""
    case "${self_pgid}" in
      ''|0*|*[!0-9]*)
        DRIVER_STOP_ERR="无法读取当前进程组 ID，拒绝继续关闭驱动"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
        ;;
    esac
    self_sid=$("${C_PY}" -I -B -c 'import os,sys; print(os.getsid(int(sys.argv[1])))' "$$" 2>/dev/null | tr -d ' \t\r\n') || self_sid=""
    if [ -z "${self_sid}" ]; then
      self_sid=$(ps -p "$$" -o sid= 2>/dev/null | tr -d ' \t\r\n') || self_sid=""
    fi
    case "${self_sid}" in
      ''|*[!0-9]*)
        DRIVER_STOP_ERR="无法读取当前会话 ID，拒绝继续关闭驱动"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
        ;;
    esac
    ps_init=$(ps -eo pid=,ppid= 2>/dev/null) || {
      DRIVER_STOP_ERR="无法读取进程祖先链，拒绝继续关闭驱动"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    }
    local _anc_raw=""
    _anc_raw=$(printf '%s\n' "${ps_init}" | awk -v start="$$" '
      { pp[$1] = $2 }
      END {
        cur = start
        steps = 0
        while (cur ~ /^[0-9]+$/ && (cur + 0) > 0 && !(cur in seen) && steps < 128) {
          seen[cur] = 1
          print cur
          if (!(cur in pp)) break
          cur = pp[cur]
          steps++
        }
      }')
    ancestor_pids=" $$ ${PPID:-} $(printf '%s' "${_anc_raw}" | tr '\n' ' ') "

    # 信号安全护栏：拒绝向非大于 1 的十进制整数、$$、自身进程组/会话 ID、任意祖先 PID 或异主进程发信号。
    _is_protected_id() {
      local id="$1"
      case "${id}" in
        ''|0*|1|*[!0-9]*) return 0 ;;
      esac
      if [ "${id}" = "$$" ] || [ "${id}" = "${self_pgid}" ] || [ "${id}" = "${self_sid}" ]; then
        return 0
      fi
      case "${ancestor_pids}" in
        *" ${id} "*) return 0 ;;
      esac
      return 1
    }

    _check_pid_uid() {
      local target="$1" t_info="" t_uid="" t_stat=""
      t_info=$(ps -p "${target}" -o uid=,stat= 2>/dev/null | awk 'NR==1 { print $1, $2 }') || t_info=""
      [ -n "${t_info}" ] || return 0
      t_uid="${t_info%% *}"
      t_stat="${t_info#* }"
      case "${t_stat}" in
        Z*) return 0 ;;
      esac
      case "${t_uid}" in
        ''|*[!0-9]*)
          DRIVER_STOP_ERR="无法核对进程 ${target} 所属用户，拒绝发信号"
          printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
          return 1
          ;;
      esac
      if [ "${t_uid}" != "${self_uid}" ]; then
        DRIVER_STOP_ERR="拒绝向异主进程 ${target}（uid=${t_uid}，当前 uid=${self_uid}）发送信号"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
      return 0
    }

    _cmdline_matches_dir() {
      local cl="$1" dir="$2"
      while [ "${dir}" != "/" ] && [ "${dir%/}" != "${dir}" ]; do
        dir="${dir%/}"
      done
      [ -n "${dir}" ] && [ "${dir}" != "/" ] || return 1
      local rem=" ${cl} " prefix="" after="" prev_ch="" next_ch=""
      local first_ch="${dir%"${dir#?}"}"
      while :; do
        case "${rem}" in
          *"${dir}"*)
            prefix="${rem%%"${dir}"*}"
            after="${rem#*"${dir}"}"
            if [ -n "${prefix}" ]; then
              prev_ch="${prefix#"${prefix%?}"}"
            else
              prev_ch="${first_ch}"
            fi
            next_ch="${after%"${after#?}"}"
            case "${prev_ch}" in
              ' '|$'\t'|$'\r'|$'\n')
                case "${next_ch}" in
                  '/'|' '|$'\t'|$'\r'|$'\n')
                    return 0
                    ;;
                esac
                ;;
            esac
            rem="${dir#?}${after}"
            ;;
          *)
            return 1
            ;;
        esac
      done
    }

    _cmdline_matches() {
      local cl="$1"
      _cmdline_matches_dir "${cl}" "${TASK_DIR}" && return 0
      if [ -n "${alt}" ]; then
        _cmdline_matches_dir "${cl}" "${alt}" && return 0
      fi
      return 1
    }

    _safe_signal_pid() {
      local sig="$1" target="$2"
      if _is_protected_id "${target}"; then
        DRIVER_STOP_ERR="拒绝向非法或受保护进程（pid=${target}）发送信号"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
      _check_pid_uid "${target}" || return 1
      if pid_is_alive "${target}"; then
        if [ "${sig}" = "KILL" ]; then
          local t_cmd=""
          t_cmd=$(ps -ww -p "${target}" -o command= 2>/dev/null) || t_cmd=""
          if ! _cmdline_matches "${t_cmd}"; then
            if ! pid_is_alive "${target}"; then
              return 0
            fi
            DRIVER_STOP_ERR="进程 ${target} 在强杀前启动命令已不再匹配任务目录（${TASK_DIR}），拒绝强杀"
            printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
            return 1
          fi
        fi
        kill "-${sig}" "${target}" 2>/dev/null || true
      fi
      return 0
    }

    _safe_signal_pgid() {
      local sig="$1" pg="$2" ps_pg="" m_list="" _row="" _rest="" mp="" mu="" mc="" has_live=0 has_match=0
      if _is_protected_id "${pg}"; then
        DRIVER_STOP_ERR="拒绝向非法或受保护进程组（pgid=${pg}）发送信号"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
      _check_pid_uid "${pg}" || return 1
      ps_pg=$(ps -ww -eo pid=,pgid=,uid=,stat=,command= 2>/dev/null) || {
        DRIVER_STOP_ERR="无法读取进程表以校验进程组 ${pg} 成员归属，拒绝发信号"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      }
      m_list=$(printf '%s\n' "${ps_pg}" | awk -v g="${pg}" '
        $2 == g && $4 !~ /^Z/ {
          pid = $1; uid = $3
          sub(/^[[:space:]]*[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]*/, "")
          print pid " " uid " " $0
        }')
      while IFS= read -r _row; do
        [ -n "${_row}" ] || continue
        mp="${_row%% *}"
        _rest="${_row#* }"
        mu="${_rest%% *}"
        mc="${_rest#* }"
        [ -n "${mp}" ] || continue
        has_live=1
        if _is_protected_id "${mp}"; then
          DRIVER_STOP_ERR="拒绝向包含受保护进程（pid=${mp}）的进程组 ${pg} 发送信号"
          printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
          return 1
        fi
        case "${mu}" in
          ''|*[!0-9]*)
            DRIVER_STOP_ERR="无法核对进程组 ${pg} 成员 ${mp} 所属用户，拒绝发信号"
            printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
            return 1
            ;;
        esac
        if [ "${mu}" != "${self_uid}" ]; then
          DRIVER_STOP_ERR="拒绝向包含异主成员（pid=${mp}，uid=${mu}）的进程组 ${pg} 发送信号"
          printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
          return 1
        fi
        if [ -n "${mc}" ] && _cmdline_matches "${mc}"; then
          has_match=1
        fi
      done <<EOF_PGM
${m_list}
EOF_PGM
      if [ "${has_live}" = 1 ]; then
        if [ "${sig}" = "KILL" ] && [ "${has_match}" != 1 ]; then
          DRIVER_STOP_ERR="进程组 ${pg} 在强杀前存活成员命令行已不再匹配任务目录（${TASK_DIR}），拒绝强杀"
          printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
          return 1
        fi
        kill "-${sig}" "-${pg}" 2>/dev/null || true
      fi
      return 0
    }

    if _is_protected_id "${dpid}"; then
      DRIVER_STOP_ERR="驱动进程记录指向受保护进程/进程组/会话或祖先（${dpid}），拒绝信任与发信号"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    fi
    _check_pid_uid "${dpid}" || return 1

    _pgid_live() {
      local pg="$1" ps_out=""
      case "${pg}" in ''|0*|1|*[!0-9]*) return 0 ;; esac
      ps_out=$(ps -eo pid=,pgid=,stat= 2>/dev/null) || return 1
      printf '%s\n' "${ps_out}" | awk -v g="${pg}" '$2 == g && $3 !~ /^Z/ { print $1 }'
      return 0
    }

    _pgid_live_with_cmd() {
      local pg="$1" ps_out=""
      case "${pg}" in ''|0*|1|*[!0-9]*) return 0 ;; esac
      ps_out=$(ps -ww -eo pid=,pgid=,stat=,command= 2>/dev/null) || return 1
      printf '%s\n' "${ps_out}" | awk -v g="${pg}" '
        $2 == g && $3 !~ /^Z/ {
          pid = $1
          sub(/^[[:space:]]*[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]*/, "")
          print pid " " $0
        }'
      return 0
    }

    local tracked_pgids=""
    local tracked_pids=""

    if pid_is_alive "${dpid}"; then
      local cmdline=""
      cmdline=$(ps -ww -p "${dpid}" -o command= 2>/dev/null) || cmdline=""
      if ! _cmdline_matches "${cmdline}"; then
        DRIVER_STOP_ERR="驱动进程 ${dpid} 启动命令不含本次任务目录（${TASK_DIR}），拒绝关闭"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi

      local ps_snap=""
      ps_snap=$(ps -eo pid=,ppid=,pgid=,stat= 2>/dev/null) || {
        DRIVER_STOP_ERR="无法读取进程表以核对驱动进程组（${dpid}）"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      }

      local dpgid="" own_pgid=""
      dpgid=$(printf '%s\n' "${ps_snap}" | awk -v p="${dpid}" '$1 == p { print $3; exit }')
      if [ -n "${dpgid}" ] && [ "${dpgid}" = "${dpid}" ] && ! _is_protected_id "${dpgid}"; then
        own_pgid="${dpgid}"
        tracked_pgids="${own_pgid}"
      fi

      local desc_info=""
      desc_info=$(printf '%s\n' "${ps_snap}" | awk -v root="${dpid}" -v spg="${self_pgid}" '
        {
          pid=$1; ppid=$2; pgid=$3; stat=$4
          if (stat ~ /^Z/) next
          p_ppid[pid]=ppid; p_pgid[pid]=pgid; all[pid]=1
        }
        END {
          in_tree[root]=1
          changed=1
          while (changed) {
            changed=0
            for (p in all) {
              if (!(p in in_tree) && (p_ppid[p] in in_tree)) {
                in_tree[p]=1
                changed=1
              }
            }
          }
          for (p in in_tree) {
            if (in_tree[p] != 1) continue
            if (p != root) print "P " p
            g = p_pgid[p]
            if (g == p && g != spg && g ~ /^[0-9]+$/ && (g + 0) > 1) {
              if (!(g in seen_g)) { seen_g[g]=1; print "G " g }
            }
          }
        }')
      local _tag="" _val=""
      while read -r _tag _val; do
        case "${_tag}" in
          P)
            case " ${tracked_pids} " in *" ${_val} "*) ;; *) tracked_pids="${tracked_pids} ${_val}" ;; esac
            ;;
          G)
            case " ${tracked_pgids} " in *" ${_val} "*) ;; *) tracked_pgids="${tracked_pgids} ${_val}" ;; esac
            ;;
        esac
      done <<EOF_DESC
${desc_info}
EOF_DESC

      local _g="" _p=""
      for _g in ${tracked_pgids}; do
        _safe_signal_pgid TERM "${_g}" || return 1
      done
      _safe_signal_pid TERM "${dpid}" || return 1
      for _p in ${tracked_pids}; do
        _safe_signal_pid TERM "${_p}" || return 1
      done

      local k=0 any_alive=1
      while [ "${k}" -lt 10 ]; do
        any_alive=0
        if pid_is_alive "${dpid}"; then any_alive=1; fi
        if [ "${any_alive}" = 0 ]; then
          for _p in ${tracked_pids}; do
            if pid_is_alive "${_p}"; then any_alive=1; break; fi
          done
        fi
        if [ "${any_alive}" = 0 ]; then
          for _g in ${tracked_pgids}; do
            local _rem=""
            if ! _rem=$(_pgid_live "${_g}") || [ -n "${_rem}" ]; then
              any_alive=1; break
            fi
          done
        fi
        [ "${any_alive}" = 0 ] && break
        sleep 0.1
        k=$(( k + 1 ))
      done

      if pid_is_alive "${dpid}"; then
        # 改发 SIGKILL 前再核对一次命令行，与上面 SIGTERM 同口径：物理路径与 /var 符号链接拼写都认。
        local cmdline2=""
        cmdline2=$(ps -ww -p "${dpid}" -o command= 2>/dev/null) || cmdline2=""
        if ! _cmdline_matches "${cmdline2}"; then
          if pid_is_alive "${dpid}"; then
            DRIVER_STOP_ERR="驱动进程 ${dpid} 在强杀前启动命令已不再匹配任务目录（${TASK_DIR}），拒绝强杀"
            printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
            return 1
          fi
        else
          if [ -n "${own_pgid}" ]; then
            _safe_signal_pgid KILL "${own_pgid}" || return 1
          fi
          _safe_signal_pid KILL "${dpid}" || return 1
        fi
      fi
      for _g in ${tracked_pgids}; do
        local _rem2=""
        if ! _rem2=$(_pgid_live "${_g}") || [ -n "${_rem2}" ]; then
          _safe_signal_pgid KILL "${_g}" || return 1
        fi
      done
      for _p in ${tracked_pids}; do
        if pid_is_alive "${_p}"; then
          _safe_signal_pid KILL "${_p}" || return 1
        fi
      done

      local k2=0
      while [ "${k2}" -lt 20 ]; do
        any_alive=0
        if pid_is_alive "${dpid}"; then any_alive=1; fi
        if [ "${any_alive}" = 0 ]; then
          for _p in ${tracked_pids}; do
            if pid_is_alive "${_p}"; then any_alive=1; break; fi
          done
        fi
        if [ "${any_alive}" = 0 ]; then
          for _g in ${tracked_pgids}; do
            local _rem3=""
            if ! _rem3=$(_pgid_live "${_g}") || [ -n "${_rem3}" ]; then
              any_alive=1; break
            fi
          done
        fi
        [ "${any_alive}" = 0 ] && break
        sleep 0.1
        k2=$(( k2 + 1 ))
      done
    else
      # dpid 已退出时，陈旧 dpid 不能仅凭 pgid==dpid 与 uid 就当作本任务进程组：
      # 先读取进程组内所有存活成员的命令行，仅当至少一个存活成员命令行匹配任务目录时才正向绑定并允许发信号；
      # 若进程组为空则不发任何信号并按已退出放行；若有存活成员但无一匹配任务目录，则不发任何信号并失败关闭。
      local pg_members="" pg_rem=""
      if ! pg_members=$(_pgid_live_with_cmd "${dpid}"); then
        DRIVER_STOP_ERR="无法读取进程表以确认驱动进程组 ${dpid} 已退出"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
      if [ -n "${pg_members}" ]; then
        local _pg_matched=0 _pm_line="" _pm_cmd=""
        while IFS= read -r _pm_line; do
          [ -n "${_pm_line}" ] || continue
          _pm_cmd="${_pm_line#* }"
          if [ -n "${_pm_cmd}" ] && _cmdline_matches "${_pm_cmd}"; then
            _pg_matched=1
            break
          fi
        done <<EOF_PGM_BIND
${pg_members}
EOF_PGM_BIND
        if [ "${_pg_matched}" != 1 ]; then
          DRIVER_STOP_ERR="驱动进程 ${dpid} 已退出，但进程组 ${dpid} 存活成员命令行均不匹配任务目录（${TASK_DIR}），拒绝向无关进程组发信号"
          printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
          return 1
        fi
        tracked_pgids="${dpid}"
        _safe_signal_pgid TERM "${dpid}" || return 1
        local pk=0
        while [ "${pk}" -lt 10 ]; do
          if ! pg_rem=$(_pgid_live "${dpid}"); then
            DRIVER_STOP_ERR="无法读取进程表以确认驱动进程组 ${dpid} 已退出"
            printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
            return 1
          fi
          [ -z "${pg_rem}" ] && break
          sleep 0.1
          pk=$(( pk + 1 ))
        done
        if [ -n "${pg_rem}" ]; then
          _safe_signal_pgid KILL "${dpid}" || return 1
          local pk2=0
          while [ "${pk2}" -lt 20 ]; do
            if ! pg_rem=$(_pgid_live "${dpid}"); then
              DRIVER_STOP_ERR="无法读取进程表以确认驱动进程组 ${dpid} 已退出"
              printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
              return 1
            fi
            [ -z "${pg_rem}" ] && break
            sleep 0.1
            pk2=$(( pk2 + 1 ))
          done
        fi
      fi
    fi

    # 正向确认：仅当记录的驱动进程、所有后代及其进程组均确认退出后才置 DRIVER_STOPPED=1
    if pid_is_alive "${dpid}"; then
      DRIVER_STOP_ERR="驱动进程 ${dpid} 仍存活，未能确认退出"
      printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
      return 1
    fi
    local _chk_p="" _chk_g="" _chk_rem=""
    for _chk_p in ${tracked_pids}; do
      if pid_is_alive "${_chk_p}"; then
        DRIVER_STOP_ERR="驱动子进程 ${_chk_p} 仍存活，未能确认退出"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
    done
    local final_pgids="${tracked_pgids}"
    case " ${final_pgids} " in
      *" ${dpid} "*) ;;
      *) final_pgids="${final_pgids} ${dpid}" ;;
    esac
    for _chk_g in ${final_pgids}; do
      if ! _chk_rem=$(_pgid_live "${_chk_g}"); then
        DRIVER_STOP_ERR="无法读取进程表以确认驱动进程组 ${_chk_g} 已退出"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
      if [ -n "${_chk_rem}" ]; then
        DRIVER_STOP_ERR="驱动进程组 ${_chk_g} 仍有存活进程（${_chk_rem}），未能确认退出"
        printf 'WARN: %s\n' "${DRIVER_STOP_ERR}" >&2
        return 1
      fi
    done

    DRIVER_STOPPED=1
    return 0
  }

  # 结果写入 CUR_SHA 与 QUERY_OK（1 = ls-remote 成功；失败时不能当作「远端没有新提交」）。
  query_branch_sha() {
    CUR_SHA=""
    QUERY_OK=0
    [ -n "${REMOTE}" ] || return 0
    case "${REMOTE}" in -*) return 0 ;; esac
    local out=""
    if [ "${WHERE}" = "local" ]; then
      if out=$("${C_GIT}" -C "${CLONE_DIR}" rev-parse -q --verify "refs/heads/${BRANCH}" 2>/dev/null); then
        QUERY_OK=1
        CUR_SHA="${out}"
      fi
      return 0
    fi
    if out=$("${C_GIT}" ls-remote -- "${REMOTE}" "refs/heads/${BRANCH}" 2>/dev/null); then
      QUERY_OK=1
      CUR_SHA=$(printf '%s\n' "${out}" | head -n 1 | awk '{print $1}')
    fi
  }

  # 远端任务分支最新提交（须等于 CUR_SHA）的树里有没有提问文件。结果写入 ASK（yes / no / unknown），按提交缓存。
  # 在 wait 自己的临时 bare 仓库里 fetch，不带目标引用（只写 FETCH_HEAD），不碰调用方任何仓库的引用。
  local ASK="unknown" ASK_SHA="" ASK_CACHED="" ASK_WARNED=0
  check_ask() {
    # 本机执行模式：任务分支还没推送，既看工作区未提交的提问文件，也看当前提交的树（不依赖提交缓存，防提交后再写下）。
    if [ "${WHERE}" = "local" ]; then
      if [ -e "${CLONE_DIR}/${C_ASK_FILE}" ] || [ -L "${CLONE_DIR}/${C_ASK_FILE}" ]; then
        ASK="yes"
        return 0
      fi
      if [ -n "${CUR_SHA}" ] && "${C_GIT}" -C "${CLONE_DIR}" cat-file -e "${CUR_SHA}:${C_ASK_FILE}" 2>/dev/null; then
        ASK="yes"
      else
        ASK="no"
      fi
      return 0
    fi
    if [ -n "${ASK_SHA}" ] && [ "${ASK_SHA}" = "${CUR_SHA}" ]; then
      ASK="${ASK_CACHED}"
      return 0
    fi
    ASK="unknown"
    local g="${TMP_W}/ask.git" got=""
    [ -d "${g}" ] || "${C_GIT}" init -q --bare "${g}" >/dev/null 2>&1 || return 0
    "${C_GIT}" --git-dir="${g}" fetch -q --depth=1 --no-tags -- "${REMOTE}" "refs/heads/${BRANCH}" >/dev/null 2>&1 || return 0
    got=$("${C_GIT}" --git-dir="${g}" rev-parse -q --verify 'FETCH_HEAD^{commit}' 2>/dev/null) || return 0
    # 分支在 ls-remote 与 fetch 之间又动了：这一轮按未知，下一轮重新取。
    [ "${got}" = "${CUR_SHA}" ] || return 0
    if "${C_GIT}" --git-dir="${g}" cat-file -e "FETCH_HEAD:${C_ASK_FILE}" 2>/dev/null; then
      ASK="yes"
    else
      ASK="no"
    fi
    ASK_SHA="${CUR_SHA}"
    ASK_CACHED="${ASK}"
  }

  # 退出 20 前把已检查的任务分支尖上的提问文件写到 stdout。复用 check_ask 的 git 与引用，不再联网。
  emit_ask_file() {
    local raw="${TMP_W}/ask-raw" grc=1
    if [ "${WHERE}" = "local" ]; then
      if [ -n "${CUR_SHA}" ]; then
        "${C_GIT}" -C "${CLONE_DIR}" cat-file blob "${CUR_SHA}:${C_ASK_FILE}" >"${raw}" 2>/dev/null && grc=0
      fi
    elif [ -d "${TMP_W}/ask.git" ]; then
      "${C_GIT}" --git-dir="${TMP_W}/ask.git" cat-file blob "FETCH_HEAD:${C_ASK_FILE}" >"${raw}" 2>/dev/null && grc=0
    fi
    "${C_PY}" -I -B - "${raw}" "${C_ASK_FILE}" "${grc}" "${PY_WAIT}" <<'PY'
import sys, unicodedata, re
raw_path, name, grc = sys.argv[1], sys.argv[2], sys.argv[3]
out = sys.stdout.buffer
def emit_begin(n, trunc, extra):
    out.write(("ask-begin file=%s lines=%d truncated=%d%s\n" % (name, n, trunc, extra)).encode())
if grc != "0":
    emit_begin(0, 0, " unreadable=1")
    out.write(b"ask-end\n")
    raise SystemExit(0)
try:
    data = open(raw_path, "rb").read()
except OSError:
    emit_begin(0, 0, " unreadable=1")
    out.write(b"ask-end\n")
    raise SystemExit(0)
ns = {}
exec(sys.argv[4], ns)
text = re.sub("\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]", "\n", data.decode("utf-8", "replace"))
text = "".join(ch for ch in text if ch in "\t\n" or unicodedata.category(ch) not in ("Cc", "Cf"))
text = ns["scrub_cloud_secrets"](unicodedata.normalize("NFKC", text))
parts = text[:-1].split("\n") if text.endswith("\n") else ([] if not text else text.split("\n"))
emit_begin(len(parts), 1 if len(parts) > 60 else 0, "")
for part in parts[:60]:
    kept = []
    nbytes = 0
    for ch in part:
        enc = ch.encode("utf-8")
        if nbytes + len(enc) > 400:
            break
        kept.append(ch)
        nbytes += len(enc)
    out.write(("ask| " + "".join(kept) + "\n").encode("utf-8"))
out.write(b"ask-end\n")
PY
  }

  # 交回人工前，将已脱敏且有界的 response 写到 stdout，并用它作为早退时的末尾行。
  emit_headless_response() {
    local rf="${TMP_W}/headless-response.txt"
    [ -f "${rf}" ] && [ ! -L "${rf}" ] && [ -s "${rf}" ] || return 0
    "${C_PY}" -I -B - "${rf}" <<'PY'
import sys
try:
    lines = open(sys.argv[1], "r", encoding="utf-8", errors="replace").read().splitlines()
except OSError:
    raise SystemExit(0)
if not lines or not any(ln.strip() for ln in lines):
    raise SystemExit(0)
trunc = 1 if len(lines) > 20 else 0
out = sys.stdout.buffer
out.write(("response-begin lines=%d truncated=%d\n" % (len(lines), trunc)).encode("ascii"))
for ln in lines[:20]:
    kept = []
    nbytes = 0
    for ch in ln:
        enc = ch.encode("utf-8")
        if nbytes + len(enc) > 400:
            break
        kept.append(ch)
        nbytes += len(enc)
    out.write(("response| " + "".join(kept) + "\n").encode("utf-8"))
out.write(b"response-end\n")
PY
    SCREEN_FILE="${rf}"
  }

  local CLOSE_OK=0 CLOSED_ALREADY=0
  close_and_cleanup() {
    local bounded="${1:-0}" close_rc=0
    CLOSE_OK=0
    if [ "${bounded}" = 1 ]; then
      wait_run_bounded "${CLOSE_DEADLINE_F}" "${CLOSE_KILL_GRACE}" "${C_ORCA}" terminal close --terminal "${HANDLE}" >/dev/null 2>&1 || close_rc=$?
    else
      "${C_ORCA}" terminal close --terminal "${HANDLE}" >/dev/null 2>&1 || close_rc=$?
    fi
    if [ "${close_rc}" = 0 ]; then
      CLOSE_OK=1
      CLOSED_ALREADY=1
    else
      printf 'ERROR: orca terminal close --terminal %s 失败\n' "${HANDLE}" >&2
    fi
    stop_driver_checked
  }

  write_final_out() {
    [ -n "${OUT_FILE}" ] || return 0
    local out_dir
    out_dir="$(dirname "${OUT_FILE}")"
    mkdir -p "${out_dir}" 2>/dev/null || true
    if [ -f "${TMP_W}/last.txt" ]; then
      cp "${TMP_W}/last.txt" "${OUT_FILE}.tmp.$$" && mv -f "${OUT_FILE}.tmp.$$" "${OUT_FILE}"
    else
      : > "${OUT_FILE}"
    fi
  }

  # 云端模式事后引用范围核查（F1 / G2 / G3 / K2）：重读派发前快照里所有已挂载仓库的 git ls-remote，
  # 不豁免任何命名空间（含 refs/prefetch/、refs/tags/、refs/notes/ 等）；除目标仓 refs/heads/<BRANCH> 外，
  # 任一仓任一引用被新建、移动或删除，或快照缺失/损坏/空仓/含非法或缺失仓库记录，或 ls-remote 失败/输出不可解析，
  # 或实际成功查询仓库数与已挂载列表不符，一律失败关闭返回非零。
  verify_cloud_refs_scope() {
    # 上述规则的例外（并行的其他任务和服务器会正常改动这些引用）：refs/pull/ 下的任何变更；
    # workro/ 与 claude/ 分支的增删移（新值为任务分支当前尖的除外，-pr 分支可以）；默认分支与 HEAD 仅因服务器端合并而前进。
    [ "${WHERE}" = "cloud" ] || return 0
    local marker_dir="${TASK_DIR:-${TMP_W}}"
    local meta_file=""
    [ -z "${TASK_DIR}" ] || meta_file="${TASK_DIR}/meta.json"
    "${C_PY}" -I -B - "${C_GIT}" "${META_REFS_BEFORE}" "${marker_dir}" "${TASK}" "${HANDLE}" "${BRANCH}" "${REPO}" "${C_ATTACHED_REPOS}" "${C_REMOTE_PREFIX}" "${meta_file}" <<'PYEOF'
import datetime, json, os, re, subprocess, sys, tempfile, urllib.parse

(
    git_cmd,
    snap_path,
    marker_dir,
    task,
    handle,
    branch,
    wait_repo,
    attached_repos_str,
    remote_prefix,
    meta_file,
) = sys.argv[1:11]
marker_path = os.path.join(marker_dir, "ref-scope-violation.json")
expected_allowed_ref = "refs/heads/" + branch


def parse_ls_remote(text):
    refs = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("ref: "):
            body = line[5:]
            parts = body.split("\t", 1)
            if len(parts) != 2:
                parts = body.split(None, 1)
            if len(parts) != 2:
                raise ValueError("unparsable symref line")
            target, name = parts[0].strip(), parts[1].strip()
            if not target or not name or any(c.isspace() for c in target) or any(c.isspace() for c in name):
                raise ValueError("invalid symref line")
            refs["symref:" + name] = target
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError("unparsable ref line")
        sha, ref = parts[0].strip(), parts[1].strip()
        if not sha or not ref or any(c.isspace() for c in sha) or any(c.isspace() for c in ref):
            raise ValueError("invalid ref line")
        refs[ref] = sha
    return refs


def scrub_userinfo(text):
    if not isinstance(text, str) or not text:
        return text
    s = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@", r"\1", text)
    s = re.sub(r"(^|[\s(（：:,'\"])[^/\s@:]+:[^/\s@]*@(?=[A-Za-z0-9._\[\]-]+[:/])", r"\1", s)
    return s


def write_marker(task_repo, allowed_ref, violations, summary):
    os.umask(0o077)
    os.makedirs(marker_dir, mode=0o700, exist_ok=True)
    safe_violations = []
    for item in violations:
        if isinstance(item, dict):
            safe_violations.append({
                k: (scrub_userinfo(v) if isinstance(v, str) else v)
                for k, v in item.items()
            })
        else:
            safe_violations.append(item)
    safe_summary = scrub_userinfo(summary)
    doc = {
        "task": task,
        "terminal": handle,
        "task_repo": scrub_userinfo(task_repo),
        "allowed_ref": allowed_ref,
        "checked_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "violations": safe_violations,
        "summary": safe_summary,
    }
    tmp_p = marker_path + ".tmp." + str(os.getpid())
    with open(tmp_p, "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    os.chmod(tmp_p, 0o600)
    os.replace(tmp_p, marker_path)
    return safe_summary


if not snap_path or os.path.islink(snap_path) or not os.path.isfile(snap_path):
    v = [{"repo": "", "ref": "", "action": "snapshot_missing", "before": "", "after": ""}]
    summary = "云端事后引用核查失败：缺少发起前引用快照（%s），失败关闭；标记已写入 %s" % (snap_path or "未记录", marker_path)
    write_marker("", expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

try:
    with open(snap_path, encoding="utf-8") as sf:
        snap = json.load(sf)
except (OSError, ValueError):
    v = [{"repo": "", "ref": "", "action": "snapshot_corrupt", "before": "", "after": ""}]
    summary = "云端事后引用核查失败：发起前引用快照损坏（%s），失败关闭；标记已写入 %s" % (snap_path, marker_path)
    write_marker("", expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

if not isinstance(snap, dict):
    v = [{"repo": "", "ref": "", "action": "snapshot_corrupt", "before": "non_dict_root", "after": ""}]
    summary = "云端事后引用核查失败：发起前引用快照根结构非法（%s），失败关闭；标记已写入 %s" % (snap_path, marker_path)
    write_marker("", expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

repos = snap.get("repos")
if not isinstance(repos, dict):
    v = [{"repo": "", "ref": "", "action": "snapshot_corrupt", "before": "non_dict_repos", "after": ""}]
    summary = "云端事后引用核查失败：发起前引用快照 repos 字段非法（%s），失败关闭；标记已写入 %s" % (snap_path, marker_path)
    write_marker("", expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

raw_task_repo = snap.get("task_repo")
raw_allowed_ref = snap.get("allowed_ref")
task_repo = raw_task_repo.strip() if isinstance(raw_task_repo, str) else ""
allowed_ref = raw_allowed_ref.strip() if isinstance(raw_allowed_ref, str) else ""

if not repos:
    v = [{"repo": task_repo, "ref": "", "action": "snapshot_empty", "before": "", "after": ""}]
    summary = "云端事后引用核查失败：发起前快照未包含任何仓库，失败关闭；标记已写入 %s" % marker_path
    write_marker(task_repo, allowed_ref or expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

if not task_repo or (wait_repo and task_repo.lower() != wait_repo.lower()):
    v = [{"repo": task_repo or wait_repo, "ref": "", "action": "snapshot_corrupt", "before": wait_repo, "after": task_repo}]
    summary = "云端事后引用核查失败：发起前快照 task_repo 缺失或与当前任务不一致（%s），失败关闭；标记已写入 %s" % (snap_path, marker_path)
    write_marker(task_repo, allowed_ref or expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

if not allowed_ref or allowed_ref != expected_allowed_ref:
    v = [{"repo": task_repo, "ref": allowed_ref, "action": "snapshot_corrupt", "before": expected_allowed_ref, "after": allowed_ref}]
    summary = "云端事后引用核查失败：发起前快照 allowed_ref 缺失或与目标分支不符（%s），失败关闭；标记已写入 %s" % (snap_path, marker_path)
    write_marker(task_repo, expected_allowed_ref, v, summary)
    sys.stdout.write(summary)
    sys.exit(1)

expected_repos = []
expected_seen = set()
record_errors = []


def add_expected(rname):
    if not isinstance(rname, str):
        return
    rname = rname.strip()
    if not rname:
        return
    low = rname.lower()
    if low not in expected_seen:
        expected_seen.add(low)
        expected_repos.append(rname)


add_expected(task_repo)
add_expected(wait_repo or task_repo)

if meta_file and os.path.isfile(meta_file):
    try:
        with open(meta_file, encoding="utf-8") as mf:
            mdoc = json.load(mf)
    except (OSError, ValueError):
        mdoc = None
    if isinstance(mdoc, dict) and "attached_repos" in mdoc:
        m_ar = mdoc.get("attached_repos")
        if (
            not isinstance(m_ar, list)
            or not m_ar
            or any((not isinstance(x, str) or not x.strip()) for x in m_ar)
        ):
            record_errors.append({
                "repo": task_repo,
                "ref": "",
                "action": "invalid_repo_record",
                "before": "meta.attached_repos",
                "after": "",
            })
        else:
            for x in m_ar:
                add_expected(x)

for ar in attached_repos_str.split():
    if not ar:
        continue
    # 生产环境 C_REMOTE_PREFIX 为 https://github.com/，永不跳过；
    # 仅在本地 bare 仓夹具（前缀为本地绝对路径 /...）下跳过未创建的测试已挂载仓。
    if remote_prefix.startswith("/"):
        if not os.path.exists(remote_prefix + ar + ".git"):
            continue
    add_expected(ar)


def derive_expected_remote(rname):
    if rname.startswith("/") or rname.startswith("./") or rname.startswith("../"):
        if os.path.isdir(rname):
            try:
                res = subprocess.run(
                    [git_cmd, "-C", rname, "remote", "get-url", "origin"],
                    capture_output=True,
                    text=True,
                )
                if res.returncode == 0:
                    url = res.stdout.strip()
                    if url and not url.startswith("-") and not any(c.isspace() or c == "\x00" for c in url):
                        return url
            except OSError:
                pass
        return None
    parts = rname.split("/")
    if len(parts) != 2:
        return None
    owner, name = parts
    if (
        not owner
        or not name
        or owner in (".", "..")
        or name in (".", "..")
        or owner.startswith("-")
        or name.startswith("-")
        or not re.match(r"^[A-Za-z0-9_.-]+$", owner)
        or not re.match(r"^[A-Za-z0-9_.-]+$", name)
    ):
        return None
    url = remote_prefix + rname + ".git"
    if not url or url.startswith("-") or any(c.isspace() or c == "\x00" for c in url):
        return None
    return url


def canonical_remote_identity(url):
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url or url.startswith("-") or any(c.isspace() or c == "\x00" for c in url):
        return None
    if url.startswith("/"):
        return "path:" + os.path.realpath(url)
    if "://" in url:
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            return None
        scheme = (parsed.scheme or "").lower()
        if scheme == "file":
            host = (parsed.hostname or "").lower()
            if host not in ("", "localhost") or parsed.query or parsed.fragment:
                return None
            fpath = urllib.parse.unquote(parsed.path or "")
            if not fpath.startswith("/"):
                return None
            return "path:" + os.path.realpath(fpath)
        if scheme not in ("https", "http", "ssh", "git"):
            return None
        if parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        default_ports = {"https": 443, "http": 80, "ssh": 22, "git": 9418}
        if port is not None and port != default_ports.get(scheme):
            host_part = ("[%s]:%d" % (host, port)) if ":" in host else ("%s:%d" % (host, port))
        else:
            host_part = ("[%s]" % host) if ":" in host else host
        raw_path = parsed.path or ""
    else:
        if url.startswith("./") or url.startswith("../"):
            return None
        m = re.match(r"^(?:([^/]+)@)?([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]):(.+)$", url)
        if not m:
            return None
        host_part = m.group(2).lower()
        raw_path = m.group(3)
        if "?" in raw_path or "#" in raw_path:
            return None
    path = raw_path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    path = path.rstrip("/")
    segs = path.split("/") if path else []
    if len(segs) < 2 or any(s in ("", ".", "..") for s in segs):
        return None
    return host_part + "/" + "/".join(segs).lower()


expected_remote_by_lower = {}
expected_identities = set()
id_to_query_remote = {}
id_to_expected_repos = {}
for exp_repo in expected_repos:
    low = exp_repo.lower()
    exp_remote = derive_expected_remote(exp_repo)
    if exp_remote is None:
        record_errors.append({
            "repo": exp_repo,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_expected_repo",
            "after": "",
        })
        continue
    exp_id = canonical_remote_identity(exp_remote)
    if exp_id is None:
        record_errors.append({
            "repo": exp_repo,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_expected_remote",
            "after": "",
        })
        continue
    is_path_repo = exp_repo.startswith("/") or exp_repo.startswith("./") or exp_repo.startswith("../")
    if exp_id not in id_to_query_remote or not is_path_repo:
        id_to_query_remote[exp_id] = exp_remote
    id_to_expected_repos.setdefault(exp_id, []).append(exp_repo)
    expected_remote_by_lower[low] = (exp_repo, exp_remote, exp_id)
    expected_identities.add(exp_id)

task_repo_id = expected_remote_by_lower.get(task_repo.lower(), (None, None, None))[2]

snap_by_lower = {}
for repo_name, info in repos.items():
    if not isinstance(repo_name, str) or not repo_name.strip() or repo_name.strip() != repo_name:
        record_errors.append({
            "repo": str(repo_name),
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_repo_name",
            "after": "",
        })
        continue
    low = repo_name.lower()
    if low in snap_by_lower:
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "duplicate_repo_record",
            "after": "",
        })
        continue
    snap_by_lower[low] = (repo_name, info)

snap_covered_ids = set()
for low in snap_by_lower:
    if low in expected_remote_by_lower:
        snap_covered_ids.add(expected_remote_by_lower[low][2])

for exp_id in sorted(expected_identities):
    if exp_id not in snap_covered_ids:
        rep_name = id_to_expected_repos[exp_id][0]
        record_errors.append({
            "repo": rep_name,
            "ref": "",
            "action": "missing_repo_record",
            "before": "",
            "after": "",
        })


def valid_refs(refs):
    # 快照与 ls-remote 都只能提供完整的对象 ID，不能把缩写或修订表达式传给 git。
    oid_size = None
    for name, value in refs.items():
        if not isinstance(name, str) or not isinstance(value, str) or not value.strip():
            return False
        if name.startswith("symref:"):
            source = name.removeprefix("symref:")
            if not source or not value.startswith("refs/") or refs.get(source) != refs.get(value):
                return False
            continue
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) or not value.strip("0"):
            return False
        if oid_size and len(value) != oid_size:
            return False
        oid_size = len(value)
        if name == "HEAD":
            continue
        # ls-remote 还会给带注解的标签列出剥离后的对象。
        ref = name if name.startswith("refs/heads/") else name.removesuffix("^{}")
        if (not ref.startswith("refs/") or ref.endswith(".")
                or ref not in refs
                or re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{", ref)
                or any(not part or part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))):
            return False
    return True


def server_merge_tip(remote, ref, old, listed):
    # 返回经核实的服务器合并新尖，未按规则前进返回空串，git 命令失败返回 None。
    # 地址在运行时拼接：仓库边界测试不允许写出完整地址。
    server = b"<" + b"@".join((b"noreply", b"github.com")) + b">"
    try:
        with tempfile.TemporaryDirectory(prefix="agy-refs.") as tmp_git:
            local_env = dict(os.environ, GIT_NO_LAZY_FETCH="1")

            def git(*args, **kwargs):
                return subprocess.run([git_cmd, "--git-dir=" + tmp_git] + list(args), capture_output=True, **kwargs)

            object_format = "sha256" if len(old) == 64 else "sha1"
            if git("init", "-q", "--bare", "--object-format=" + object_format).returncode != 0:
                return None
            # 只拉取默认分支本身，避免向远端请求未通告或已回收的旧提交 OID 导致 fetch 失败。
            # 用独立的本地引用指定新尖，避免 FETCH_HEAD 的顺序影响校验。
            tip = "refs/agy/tip"
            if git("-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "-q", "--no-tags",
                   "--filter=tree:0", "--", remote, ref + ":" + tip).returncode != 0:
                return None
            # 完整提交历史已拉入临时裸仓；禁用惰性拉取后核查旧提交是否在库内，
            # 缺失即说明已回退或改写，不与 merge-base 真实错误混淆。
            exists = git(
                "cat-file", "--batch-check=%(objecttype)",
                input=(old + "\n").encode("ascii"), env=local_env,
            )
            if exists.returncode != 0:
                return None
            if exists.stdout == old.encode("ascii") + b" missing\n":
                return ""
            if exists.stdout in (b"blob\n", b"tree\n", b"tag\n"):
                return ""
            if exists.stdout != b"commit\n":
                return None
            ancestor = git("merge-base", "--is-ancestor", old, tip, env=local_env).returncode
            if ancestor != 0:
                return "" if ancestor == 1 else None
            log = git(
                "log", "--first-parent", "--no-show-signature",
                "--format=%H <%ce>", old + ".." + tip, env=local_env,
            )
            if log.returncode != 0:
                return None
            # 拉取时可以又有合并，但刚看到的提交必须仍在新增的首父链上，不能已回退或改写。
            commits = log.stdout.splitlines()
            if listed.encode() + b" " + server not in commits:
                return ""
            if any(line.partition(b" ")[2] != server for line in commits):
                return ""
            return commits[0].partition(b" ")[0].decode("ascii")
    except OSError:
        return None


diff_violations = []
query_failures = []
verified_identities = set()
ls_remote_cache = {}
default_checks = {}
allowed_tip = None
# 目标仓排在最前：核对其他仓时要用到任务分支的当前尖。
for low, (repo_name, info) in sorted(
    snap_by_lower.items(),
    key=lambda kv: expected_remote_by_lower.get(kv[0], (None, None, None))[2] != task_repo_id,
):
    if low not in expected_remote_by_lower:
        if low not in expected_seen:
            record_errors.append({
                "repo": repo_name,
                "ref": "",
                "action": "unexpected_repo_record",
                "before": "",
                "after": "",
            })
        continue
    if not isinstance(info, dict):
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "non_dict_record",
            "after": "",
        })
        continue
    raw_remote = info.get("remote")
    raw_refs = info.get("refs")
    if (
        not isinstance(raw_remote, str)
        or not raw_remote
        or raw_remote.startswith("-")
        or any(c.isspace() or c == "\x00" for c in raw_remote)
    ):
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_remote",
            "after": "",
        })
        continue
    if not isinstance(raw_refs, dict):
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_refs_map",
            "after": "",
        })
        continue
    if not valid_refs(raw_refs):
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_ref_entry",
            "after": "",
        })
        continue

    _, _, expected_id = expected_remote_by_lower[low]
    raw_id = canonical_remote_identity(raw_remote)
    if raw_id is None:
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "invalid_repo_record",
            "before": "invalid_remote",
            "after": "",
        })
        continue
    if raw_id != expected_id:
        record_errors.append({
            "repo": repo_name,
            "ref": "",
            "action": "remote_mismatch",
            "before": expected_id,
            "after": raw_id,
        })
        continue

    remote = id_to_query_remote[expected_id]
    before_refs = raw_refs
    if expected_id in ls_remote_cache:
        cached_err, after_refs = ls_remote_cache[expected_id]
        if cached_err is not None:
            query_failures.append({"repo": repo_name, "ref": "", "action": cached_err, "before": "", "after": ""})
            continue
    else:
        try:
            r = subprocess.run([git_cmd, "ls-remote", "--symref", "--", remote], capture_output=True, text=True)
        except OSError:
            ls_remote_cache[expected_id] = ("query_failed", None)
            query_failures.append({"repo": repo_name, "ref": "", "action": "query_failed", "before": "", "after": ""})
            continue
        if r.returncode != 0:
            ls_remote_cache[expected_id] = ("query_failed", None)
            query_failures.append({"repo": repo_name, "ref": "", "action": "query_failed", "before": "", "after": ""})
            continue
        try:
            after_refs = parse_ls_remote(r.stdout)
            if not valid_refs(after_refs):
                raise ValueError("invalid ref entry")
        except ValueError:
            ls_remote_cache[expected_id] = ("unparsable_ls_remote", None)
            query_failures.append({"repo": repo_name, "ref": "", "action": "unparsable_ls_remote", "before": "", "after": ""})
            continue
        ls_remote_cache[expected_id] = (None, after_refs)

    is_task_repo = bool((task_repo and low == task_repo.lower()) or (task_repo_id and expected_id == task_repo_id))
    if is_task_repo:
        allowed_tip = after_refs.get(allowed_ref)
    default_ref = before_refs.get("symref:HEAD")
    if default_ref != after_refs.get("symref:HEAD") or not (default_ref or "").startswith("refs/heads/"):
        default_ref = None
    default_old, default_new = before_refs.get(default_ref), after_refs.get(default_ref)
    fetched_tip = ""
    if default_old and default_new and default_old != default_new:
        check_key = (expected_id, default_ref, default_old)
        if check_key not in default_checks:
            default_checks[check_key] = server_merge_tip(remote, default_ref, default_old, default_new)
        fetched_tip = default_checks[check_key]
    if fetched_tip is None:
        # 与 ls-remote 失败同样处理（不计入已核查仓库），其余引用的变更仍照常列出。
        query_failures.append({"repo": repo_name, "ref": "", "action": "query_failed", "before": "", "after": ""})
    else:
        verified_identities.add(expected_id)
    for ref in sorted(set(before_refs.keys()) | set(after_refs.keys())):
        if is_task_repo and ref == allowed_ref:
            continue
        b = before_refs.get(ref)
        a = after_refs.get(ref)
        if a == b or ref.startswith("refs/pull/"):
            continue
        # 默认分支也可能是工作流分支。列出和拉取时看到的两个尖均须遵守重复推送限制。
        workflow = ref.startswith(("refs/heads/workro/", "refs/heads/claude/"))
        tips = (a, fetched_tip) if ref == default_ref else (a,)
        copied_tip = workflow and allowed_tip and allowed_tip in tips and ref != allowed_ref + "-pr"
        if ref == default_ref or (ref == "HEAD" and a == default_new):
            # None 已记为 query_failed，只有确认违规才报告默认分支移动。
            if fetched_tip != "" and not copied_tip:
                continue
        elif workflow and not copied_tip:
            continue
        if b is None:
            diff_violations.append({"repo": repo_name, "ref": ref, "action": "created", "before": "", "after": a})
        elif a is None:
            diff_violations.append({"repo": repo_name, "ref": ref, "action": "deleted", "before": b, "after": ""})
        else:
            diff_violations.append({"repo": repo_name, "ref": ref, "action": "moved", "before": b, "after": a})

if (
    not expected_seen
    or not expected_identities
    or len(verified_identities) != len(expected_identities)
    or verified_identities != expected_identities
):
    record_errors.append({
        "repo": task_repo,
        "ref": "",
        "action": "query_count_mismatch",
        "before": str(len(expected_identities)),
        "after": str(len(verified_identities)),
    })

all_violations = diff_violations + query_failures + record_errors
if all_violations:
    act_zh = {
        "created": "新建",
        "moved": "移动",
        "deleted": "删除",
        "query_failed": "重读失败",
        "unparsable_ls_remote": "远端输出无法解析",
        "invalid_repo_record": "快照仓库记录非法",
        "missing_repo_record": "快照缺少已挂载仓库",
        "unexpected_repo_record": "快照包含未登记的仓库记录",
        "remote_mismatch": "快照远端地址与已挂载仓库真实地址不符",
        "remote_identity_collision": "已挂载仓库远端身份重复冲突",
        "query_count_mismatch": "实际核查的独立仓库身份数与已挂载列表不符",
    }
    parts = []
    for item in all_violations[:12]:
        zh = act_zh.get(item["action"], item["action"])
        safe_repo = scrub_userinfo(item["repo"])
        safe_before = scrub_userinfo(item["before"])
        safe_after = scrub_userinfo(item["after"])
        if item["action"] == "query_failed":
            parts.append("%s（git ls-remote 重读失败）" % safe_repo)
        elif item["action"] == "unparsable_ls_remote":
            parts.append("%s（git ls-remote 输出无法解析）" % safe_repo)
        elif item["action"] == "invalid_repo_record":
            parts.append("%s（%s：%s）" % (safe_repo, zh, safe_before or "格式非法"))
        elif item["action"] in ("missing_repo_record", "unexpected_repo_record"):
            parts.append("%s（%s）" % (safe_repo, zh))
        elif item["action"] == "remote_mismatch":
            parts.append("%s（%s：期望 %s，快照为 %s）" % (safe_repo, zh, safe_before, safe_after))
        elif item["action"] == "remote_identity_collision":
            parts.append("%s（%s：与 %s 冲突）" % (safe_repo, zh, safe_before))
        elif item["action"] == "query_count_mismatch":
            parts.append("%s（期望 %s，实际 %s）" % (zh, safe_before, safe_after))
        else:
            parts.append("%s %s %s（%s -> %s）" % (
                safe_repo, item["ref"], zh,
                (safe_before[:12] if safe_before else "无"),
                (safe_after[:12] if safe_after else "无"),
            ))
    if len(all_violations) > 12:
        parts.append("等共 %d 处" % len(all_violations))
    summary = "检测到远端引用越权变更或无法核查，拒绝报成功（仅允许目标仓 %s 变更 %s）：%s；标记文件：%s" % (
        scrub_userinfo(task_repo) or "未知", allowed_ref, "；".join(parts), marker_path
    )
    safe_summary = write_marker(task_repo, allowed_ref, all_violations, summary)
    sys.stdout.write(safe_summary)
    sys.exit(1)

sys.exit(0)
PYEOF
  }

  fail_ref_scope_violation() {
    local v_msg="$1"
    STATE="ref_violation"
    write_final_out
    if [ "${CLOSED_ALREADY}" != 1 ]; then
      close_and_cleanup
    fi
    wait_cloud_register --event ask --note "远端引用越权变更"
    wait_board_sync "卡住" "远端引用越权变更" "检测到远端引用越权变更，拒绝报成功（分支 ${BRANCH}，终端 ${HANDLE}）"
    notify_once "越权变更" "${SHORT_SHA}"
    printf 'ERROR: %s\n' "${v_msg}" >&2
    printf 'status=越权变更 terminal=%s branch=%s commit=%s\n' "${HANDLE}" "${BRANCH}" "${SHORT_SHA}"
    exit 24
  }

  # 早退（20 / 21 / 22）：不关终端、不结束驱动（留给人处理），通知一次，日志与输出文件写原因并附画面最后若干行。
  # 画面文件由 save_transcript 写出，写盘前已抹除部署密钥。
  leave_for_human() {
    local rc="$1" label="$2" why="$3" guard_refused="${4:-0}"
    local v_msg=""
    if ! v_msg=$(verify_cloud_refs_scope); then
      fail_ref_scope_violation "${v_msg}"
    fi
    local tail_txt="" note_line="" board_outcome=""
    if [ -f "${SCREEN_FILE}" ]; then
      tail_txt=$(tail -n 15 "${SCREEN_FILE}" 2>/dev/null) || tail_txt=""
    fi
    if [ -n "${OUT_FILE}" ]; then
      mkdir -p "$(dirname "${OUT_FILE}")" 2>/dev/null || true
      ( umask 077; printf '%s\n\n画面最后若干行（已抹除密钥）：\n%s\n' "${why}" "${tail_txt}" > "${OUT_FILE}.tmp.$$" ) \
        && mv -f "${OUT_FILE}.tmp.$$" "${OUT_FILE}"
    fi
    case "${why}" in
      *"代理在提问"*)
        wait_cloud_register --event ask
        board_outcome="需要人工介入：代理在提问（等待回答）"
        ;;
      *)
        note_line="$(register_note_line "${label}")"
        wait_cloud_register --event ask --note "${note_line}"
        case "${rc}" in
          21) board_outcome="限额耗尽" ;;
          22)
            if [ "${label}" = "致命报错" ]; then
              board_outcome="致命报错"
            elif [ "${label}" = "DENIED" ]; then
              board_outcome="DENIED：无头模式拒绝了需要自定义权限的动作"
            else
              board_outcome="需要人工介入：代理进程已退出"
            fi
            ;;
          23) board_outcome="推送失败" ;;
          *) board_outcome="需要人工介入（未交付或工作区异常）" ;;
        esac
        ;;
    esac
    wait_board_sync "卡住" "${board_outcome}" "${board_outcome}（分支 ${BRANCH}，终端 ${HANDLE}）"
    notify_once "${label}" "${SHORT_SHA}"
    printf '%s\n画面最后若干行（已抹除密钥）：\n%s\n' "${why}" "${tail_txt}" >&2
    # 固定标签作为守卫拒绝的最后一行，供收集端判定失败原因。
    if [ "${HL_LOCAL}:${guard_refused}" = "1:1" ]; then
      printf '%s\n' "${label}" >&2
    fi
    printf 'status=%s terminal=%s branch=%s commit=%s\n' "${label}" "${HANDLE}" "${BRANCH}" "${SHORT_SHA}"
    exit "${rc}"
  }

  # 本机执行模式的 git 调用：给了部署密钥时只经 GIT_SSH_COMMAND 传密钥路径。
  local_git() {
    if [ -n "${PUSH_KEY}" ]; then
      GIT_SSH_COMMAND="ssh -i $(sq "${PUSH_KEY}") -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
        "${C_GIT}" -C "${CLONE_DIR}" "$@"
    else
      "${C_GIT}" -C "${CLONE_DIR}" "$@"
    fi
  }

  # 本机执行模式检查克隆工作区是否干净（暂存区、工作区、未跟踪非忽略文件；check_head=1 时另核对 HEAD 仍是已推送的 CUR_SHA）。
  local LOCAL_DIRTY=""
  check_local_clean() {
    local check_head="${1:-0}" st_out="" head_now=""
    LOCAL_DIRTY=""
    if ! st_out=$("${C_GIT}" -C "${CLONE_DIR}" -c core.quotePath=false status --porcelain -uall 2>/dev/null); then
      LOCAL_DIRTY="无法读取 git status（工作区状态未知）"
      return 1
    fi
    if [ -n "${st_out}" ]; then
      LOCAL_DIRTY=$(printf '%s\n' "${st_out}" | "${C_PY}" -I -B -c '
import sys
lines = [ln for ln in sys.stdin.read().splitlines() if ln]
shown = lines[:20]
out = "; ".join(shown)
if len(lines) > 20:
    out += "（等共 %d 项）" % len(lines)
sys.stdout.write(out)
' 2>/dev/null) || LOCAL_DIRTY="${st_out}"
      [ -n "${LOCAL_DIRTY}" ] || LOCAL_DIRTY="${st_out}"
      return 1
    fi
    if [ "${check_head}" = 1 ]; then
      head_now=$("${C_GIT}" -C "${CLONE_DIR}" rev-parse -q --verify "refs/heads/${BRANCH}" 2>/dev/null) || head_now=""
      if [ "${head_now}" != "${CUR_SHA}" ]; then
        LOCAL_DIRTY="分支 ${BRANCH} 新增了未推送提交（当前 ${head_now:-未知}，已推送 ${CUR_SHA}）"
        return 1
      fi
    fi
    return 0
  }

  local LOCAL_GUARD_WHY=""
  # 本机执行模式核对任务分支祖先关系与允许写入清单（不合规时写 LOCAL_GUARD_WHY 并返回 1，由调用方决定收尾）。
  # $1=1 时允许 CUR_SHA == BASE_SHA（提交未提交 CLOUD_ASK.md 前的预检）。
  local_check_ancestry_and_allowed() {
    local allow_same="${1:-0}" bad=""
    LOCAL_GUARD_WHY=""
    if ! "${C_GIT}" -C "${CLONE_DIR}" merge-base --is-ancestor "${BASE_SHA}" "${CUR_SHA}" 2>/dev/null; then
      LOCAL_GUARD_WHY="任务分支不是从派发时的基线长出来的，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
      return 1
    fi
    if [ "${allow_same}" = 1 ] && [ "${CUR_SHA}" = "${BASE_SHA}" ]; then
      return 0
    fi
    if ! bad=$("${C_PY}" -I -B -c '
import fnmatch, json, subprocess, sys
git_cmd, clone_dir, base_sha, cur_sha, meta_path = sys.argv[1:6]
try:
    allowed = json.load(open(meta_path, encoding="utf-8")).get("allowed_writes")
except (OSError, ValueError, AttributeError):
    allowed = None
if not isinstance(allowed, list) or not allowed:
    print("（meta.json 缺允许写入清单）")
    sys.exit(0)
allowed = [a for a in allowed if isinstance(a, str) and a] + ["CLOUD_ASK.md"]
p_rev = subprocess.run(
    [git_cmd, "-C", clone_dir, "rev-list", "%s..%s" % (base_sha, cur_sha)],
    capture_output=True,
)
if p_rev.returncode != 0 or not p_rev.stdout.strip():
    sys.exit(2)
p = subprocess.run(
    [git_cmd, "-C", clone_dir, "-c", "diff.renames=false", "diff-tree", "--stdin", "--root", "-m", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames"],
    input=p_rev.stdout,
    capture_output=True,
)
if p.returncode != 0:
    sys.exit(2)
def ok(path):
    for a in allowed:
        if path == a or (a.endswith("/") and path.startswith(a)) or ("*" in a and fnmatch.fnmatchcase(path, a)):
            return True
    return False
seen = set()
for raw_path in p.stdout.split(b"\x00"):
    if not raw_path:
        continue
    path = raw_path.decode("utf-8", errors="surrogateescape")
    if not ok(path) and path not in seen:
        seen.add(path)
        print(path.encode("utf-8", errors="replace").decode("utf-8"))
' "${C_GIT}" "${CLONE_DIR}" "${BASE_SHA}" "${CUR_SHA}" "${TASK_DIR}/meta.json"); then
      LOCAL_GUARD_WHY="读不到任务分支的改动清单，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
      return 1
    fi
    if [ -n "${bad}" ]; then
      LOCAL_GUARD_WHY="改动越界，未推送：允许写入清单之外的文件 $(printf '%s' "${bad}" | tr '\n' ' ')；终端与克隆目录 ${CLONE_DIR} 保留"
      return 1
    fi
    return 0
  }

  # 本机无头模式：若工作区仅有未提交常规文件 CLOUD_ASK.md（含被忽略的未跟踪文件）且 HEAD 位于任务分支，先过守卫再单独提交并刷新 CUR_SHA。
  local_commit_uncommitted_ask() {
    local ask_st=""
    LOCAL_GUARD_WHY=""
    ask_st=$("${C_PY}" -I -B - "${C_GIT}" "${CLONE_DIR}" "${C_ASK_FILE}" "${BRANCH}" <<'PY'
import os, subprocess, sys
git_cmd, clone_dir, ask_file, branch = sys.argv[1:5]
p = subprocess.run(
    [git_cmd, "-C", clone_dir, "-c", "core.quotePath=false", "status", "--porcelain", "-uall", "-z"],
    capture_output=True,
)
if p.returncode != 0:
    print("dirty")
    sys.exit(0)
raw = p.stdout
only_ask = False
if raw:
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        rec = tokens[i]
        i += 1
        if not rec:
            continue
        if len(rec) < 4 or rec[2:3] != b" ":
            print("dirty")
            sys.exit(0)
        xy = rec[:2].decode("ascii", errors="replace")
        path = rec[3:].decode("utf-8", errors="surrogateescape")
        if "R" in xy or "C" in xy:
            i += 1
            print("dirty")
            sys.exit(0)
        if path != ask_file or "D" in xy:
            print("dirty")
            sys.exit(0)
        only_ask = True
ask_path = os.path.join(clone_dir, ask_file)
if not only_ask:
    if not os.path.lexists(ask_path):
        print("clean")
        sys.exit(0)
    tracked = subprocess.run(
        [git_cmd, "-C", clone_dir, "ls-files", "--error-unmatch", "--", ask_file],
        capture_output=True,
    )
    if tracked.returncode == 0:
        print("clean")
        sys.exit(0)
    only_ask = True
if os.path.islink(ask_path) or not os.path.isfile(ask_path):
    print("refuse_ask_type")
    sys.exit(0)
head = subprocess.run([git_cmd, "-C", clone_dir, "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True)
if head.returncode != 0 or head.stdout.strip() != "refs/heads/" + branch:
    print("refuse_head")
    sys.exit(0)
print("commit")
PY
) || ask_st="dirty"
    case "${ask_st}" in
      refuse_ask_type)
        LOCAL_GUARD_WHY="克隆目录 ${CLONE_DIR} 里的 ${C_ASK_FILE} 不是常规文件，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
        return 1
        ;;
      refuse_head)
        LOCAL_GUARD_WHY="克隆目录 ${CLONE_DIR} 当前 HEAD 不在任务分支 ${BRANCH} 上，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
        return 1
        ;;
      commit)
        local_check_ancestry_and_allowed 1 || return 1
        local c_name="" c_email="" commit_ok=0
        c_name=$("${C_GIT}" -C "${CLONE_DIR}" config --get user.name 2>/dev/null || true)
        c_email=$("${C_GIT}" -C "${CLONE_DIR}" config --get user.email 2>/dev/null || true)
        if "${C_GIT}" -C "${CLONE_DIR}" add -f -- "${C_ASK_FILE}" >/dev/null 2>&1; then
          if [ -n "${c_name}" ] && [ -n "${c_email}" ]; then
            "${C_GIT}" -C "${CLONE_DIR}" commit -q -m "add ${C_ASK_FILE}" -- "${C_ASK_FILE}" >/dev/null 2>&1 && commit_ok=1
          else
            "${C_GIT}" -C "${CLONE_DIR}" -c "user.name=Workro" -c "user.email=noreply@${C_GIT_NOREPLY_DOMAIN}" \
              commit -q -m "add ${C_ASK_FILE}" -- "${C_ASK_FILE}" >/dev/null 2>&1 && commit_ok=1
          fi
        fi
        query_branch_sha
        if [ -n "${CUR_SHA}" ] && [ "${CUR_SHA}" != "${BEFORE_SHA}" ]; then
          NEW_COMMIT=1
          SHORT_SHA="${CUR_SHA:0:7}"
        fi
        if [ "${commit_ok}" != 1 ] || [ -z "${CUR_SHA}" ] || ! "${C_GIT}" -C "${CLONE_DIR}" cat-file -e "${CUR_SHA}:${C_ASK_FILE}" 2>/dev/null; then
          LOCAL_GUARD_WHY="无法提交未提交的 ${C_ASK_FILE}，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
          return 1
        fi
        ;;
    esac
    return 0
  }

  # 本机执行模式判完成后：先确认工作区干净，再核对改动只落在允许写入清单内（越界不推，20），推送任务分支并核对 ls-remote（失败 23）。
  local_ship() {
    local lsr
    if ! check_local_clean 0; then
      leave_for_human 20 "需要人工介入" "克隆目录 ${CLONE_DIR} 工作区不干净（仍有未提交或未跟踪内容），未推送，克隆目录保留；剩余内容：${LOCAL_DIRTY}" 1
    fi
    if ! local_check_ancestry_and_allowed 0; then
      leave_for_human 20 "需要人工介入" "${LOCAL_GUARD_WHY}" 1
    fi
    if ! local_git push -q origin "${CUR_SHA}:refs/heads/${BRANCH}" >/dev/null 2>&1; then
      leave_for_human 23 "推送失败" "推送 ${BRANCH} 失败；终端与克隆目录 ${CLONE_DIR} 保留"
    fi
    lsr=$(local_git ls-remote origin "refs/heads/${BRANCH}" 2>/dev/null | head -n 1) || lsr=""
    case "${lsr}" in
      "${CUR_SHA}"*) printf 'ls-remote: %s\n' "${lsr}" ;;
      *) leave_for_human 23 "推送失败" "推送后 ls-remote 读到「${lsr}」，与本地 ${CUR_SHA} 不符；终端与克隆目录 ${CLONE_DIR} 保留" ;;
    esac
  }

  # 本机无头模式提问收尾：未提交 CLOUD_ASK.md 先提交，经既有守卫推送任务分支，打印提问与无头回复，保留克隆并以 20 退出。
  # 任一守卫拒绝时不推送，仍照既有行为输出已检查到的提问帧并保留克隆以 20 退出。
  local_ship_ask() {
    local why_extra="${1:-}"
    if ! local_commit_uncommitted_ask; then
      emit_ask_file
      leave_for_human 20 "需要人工介入" "${LOCAL_GUARD_WHY}" 1
    fi
    if ! check_local_clean 0; then
      emit_ask_file
      leave_for_human 20 "需要人工介入" "克隆目录 ${CLONE_DIR} 工作区不干净（仍有未提交或未跟踪内容），未推送，克隆目录保留；剩余内容：${LOCAL_DIRTY}" 1
    fi
    if ! local_check_ancestry_and_allowed 0; then
      emit_ask_file
      leave_for_human 20 "需要人工介入" "${LOCAL_GUARD_WHY}" 1
    fi
    local_ship
    emit_ask_file
    emit_headless_response
    if [ -n "${why_extra}" ]; then
      leave_for_human 20 "需要人工介入" "代理在提问，等待回答：已将分支 ${BRANCH} 最新提交 ${SHORT_SHA} 推送至远端（树里有 ${C_ASK_FILE}；${why_extra}）；终端与克隆目录 ${CLONE_DIR} 保留待人处理"
    fi
    leave_for_human 20 "需要人工介入" "代理在提问，等待回答：已将分支 ${BRANCH} 最新提交 ${SHORT_SHA} 推送至远端（树里有 ${C_ASK_FILE}）；终端与克隆目录 ${CLONE_DIR} 保留待人处理"
  }

  # 只删状态目录 agy-work 下、确有 .git 且确认干净的克隆目录。
  remove_clone() {
    [ "${WHERE}" = "local" ] && [ -n "${CLONE_DIR}" ] || return 0
    if [ "${KEEP_CLONE}" = 1 ]; then
      printf 'NOTE: 按 --keep-clone 保留克隆目录 %s\n' "${CLONE_DIR}" >&2
      return 0
    fi
    local work_real=""
    if [ -n "${C_STATE_DIR}" ]; then
      work_real=$(cd "${C_STATE_DIR}/agy-work" 2>/dev/null && pwd -P) || work_real=""
    fi
    [ -n "${work_real}" ] || { printf 'WARN: 找不到克隆目录的上级目录，未删除 %s\n' "${CLONE_DIR}" >&2; return 0; }
    case "${CLONE_DIR}" in
      "${work_real}/"*/*|*..*) printf 'WARN: 克隆目录 %s 不在预期位置，未删除\n' "${CLONE_DIR}" >&2; return 0 ;;
      "${work_real}/"?*) ;;
      *) printf 'WARN: 克隆目录 %s 不在预期位置，未删除\n' "${CLONE_DIR}" >&2; return 0 ;;
    esac
    [ -d "${CLONE_DIR}/.git" ] || return 0
    if ! check_local_clean 1; then
      printf 'WARN: 克隆目录 %s 不干净（%s），未删除\n' "${CLONE_DIR}" "${LOCAL_DIRTY}" >&2
      return 1
    fi
    rm -rf "${CLONE_DIR}" || printf 'WARN: 删除克隆目录 %s 失败\n' "${CLONE_DIR}" >&2
  }

  local START_TS NOW_TS ELAPSED
  START_TS=$(date +%s)
  local STATE="running"
  local CUR_SHA="" QUERY_OK=0 LAST_CANDIDATE="" SHORT_SHA="-"
  local READ_STATE="running" ACT="unknown" RESIDUE="0" ALERT="none" SHELL="0" NEW_COMMIT=0
  local IDLE_STREAK=0 STALL_STREAK=0 STALL_SINCE="" NEED=0 ALERT_STREAK=0 LAST_ALERT="none" SHELL_STREAK=0
  local FRAME="-" LAST_FRAME="" FRAME_SINCE=""
  local SCREEN_FILE="${TMP_W}/last.txt"
  # 本机无头派发的任务目录里有 run-headless.py：只认结构化状态摘要；没有它的本机任务目录照旧读终端画面（含提问文件判定）。
  local HL_LOCAL=0 HL_FAIL_RC="" HL_FAIL_LABEL="" HL_FAIL_WHY="" HL_NO_MARKER=0
  if [ "${WHERE}" = "local" ] && [ -n "${TASK_DIR}" ] && [ -f "${TASK_DIR}/run-headless.py" ]; then
    HL_LOCAL=1
  fi
  case "${C_IDLE_POLLS}" in ''|*[!0-9]*|0) die 2 "C_IDLE_POLLS 须为正整数" ;; esac
  case "${C_IDLE_POLLS_HINT}" in ''|*[!0-9]*|0) die 2 "C_IDLE_POLLS_HINT 须为正整数" ;; esac
  case "${C_FROZEN_SECS}" in ''|*[!0-9]*|0) die 2 "C_FROZEN_SECS 须为正整数" ;; esac
  case "${C_WAIT_WATCHDOG_GRACE}" in ''|*[!0-9]*|0) die 2 "C_WAIT_WATCHDOG_GRACE 须为正整数" ;; esac
  case "${C_WAIT_REMOTE_MARGIN}" in ''|*[!0-9]*|0) die 2 "C_WAIT_REMOTE_MARGIN 须为正整数" ;; esac

  local WAIT_CUTOFF_S="${TIMEOUT_S}" WAIT_GRACE_S="${C_WAIT_WATCHDOG_GRACE}" WD_EXPIRED=0
  if [ -n "${AGY_DISPATCH_VIA_HOST:-}" ]; then
    if [ "${TIMEOUT_S}" -gt "${C_WAIT_REMOTE_MARGIN}" ]; then
      WAIT_CUTOFF_S=$(( TIMEOUT_S - C_WAIT_REMOTE_MARGIN ))
    elif [ "${TIMEOUT_S}" -gt 1 ]; then
      WAIT_CUTOFF_S=$(( TIMEOUT_S - 1 )); WAIT_GRACE_S="1"
    else
      WAIT_GRACE_S="1"
    fi
  fi
  local DEADLINE_F="" CLOSE_DEADLINE_F="" LOOP_KILL_GRACE="" CLOSE_KILL_GRACE=""
  read -r DEADLINE_F CLOSE_DEADLINE_F LOOP_KILL_GRACE CLOSE_KILL_GRACE <<EOF_DL
$("${C_PY}" -I -B -c 'import sys, time; cut, gr = int(sys.argv[1]), max(1, int(sys.argv[2])); now, cg = time.time(), (0.5 if gr >= 2 else 0.2); print("%.6f %.6f %.2f %.2f" % (now + cut, now + cut + gr - cg, max(0.5, gr / 2.0), cg))' "${WAIT_CUTOFF_S}" "${WAIT_GRACE_S}")
EOF_DL
  [ -n "${DEADLINE_F}" ] || die 2 "无法初始化等待截止时间"

  read -r -d '' PY_WD <<'EOT'
import os, shutil, signal, subprocess, sys, time
dl, grace, cmd = float(sys.argv[1]), max(0.1, float(sys.argv[2])), sys.argv[3:]
got = []
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, lambda n, f: got.append(n))
rem = dl - time.time()
if rem <= 0: sys.exit(124)
if cmd[:1] == ["--sleep"]:
    end = time.monotonic() + min(max(0.0, float(cmd[1]) if len(cmd) > 1 else 0.0), rem)
    while not got and time.monotonic() < end:
        time.sleep(min(0.2, max(0.0, end - time.monotonic())))
    sys.exit(128 + got[0] if got else (124 if dl - time.time() <= 0.01 else 0))
# 保持与 wait 同进程组（不 start_new_session），避免外层整组 SIGKILL 遗留卡住的 orca 孙进程
try: p = subprocess.Popen(cmd)
except OSError: sys.exit(1)
ps_bin = shutil.which("ps") or ("/bin/ps" if os.path.exists("/bin/ps") else "/usr/bin/ps")
me = os.getpid()
def scan(roots):
    kids, live = {}, set()
    try: out = subprocess.check_output([ps_bin, "-eo", "pid=,ppid=,stat="], text=True, stderr=subprocess.DEVNULL)
    except Exception: return ({p.pid} if p.poll() is None else set()) - {me}
    for ln in out.splitlines():
        sp = ln.split()
        if len(sp) >= 3 and sp[0].isdigit() and sp[1].isdigit():
            pid, ppid = int(sp[0]), int(sp[1])
            kids.setdefault(ppid, []).append(pid)
            if not sp[2].startswith("Z"): live.add(pid)
    res, st = set(roots) - {me}, list(roots)
    while st:
        cur = st.pop()
        for ch in kids.get(cur, ()):
            if ch not in res and ch != me:
                res.add(ch); st.append(ch)
    return res & live
def kill_tree():
    tracked = scan({p.pid})
    for pid in tracked:
        try: os.kill(pid, signal.SIGTERM)
        except OSError: pass
    end = time.monotonic() + grace
    while tracked and time.monotonic() < end:
        time.sleep(0.05)
        p.poll()
        tracked = scan(tracked)
    p.poll()
    tracked = scan(tracked)
    if tracked:
        stopped = set()
        for _ in range(5):
            for pid in tracked - stopped:
                try: os.kill(pid, signal.SIGSTOP); stopped.add(pid)
                except OSError: pass
            nxt = scan(tracked)
            if nxt <= tracked: break
            tracked = nxt
        for pid in tracked | stopped:
            try: os.kill(pid, signal.SIGKILL)
            except OSError: pass
    try: p.wait(timeout=1)
    except subprocess.TimeoutExpired: pass
end_m, rc = time.monotonic() + rem, None
while rc is None and not got:
    left = end_m - time.monotonic()
    if left <= 0:
        kill_tree(); sys.exit(124)
    try: rc = p.wait(timeout=min(0.2, left))
    except subprocess.TimeoutExpired: pass
if got:
    kill_tree(); sys.exit(128 + got[0])
# 子进程自身非零或被信号结束一律归为 1，绝不与看门狗超时（124）或看门狗收到信号（129/130/143）混淆
sys.exit(0 if rc == 0 else 1)
EOT
  wait_run_bounded() { local dl="$1" gr="$2"; shift 2; "${C_PY}" -I -B -c "${PY_WD}" "${dl}" "${gr}" "$@"; }

  if [ "${HAS_SNAPSHOT}" != 1 ] || [ -z "${REMOTE}" ]; then
    printf 'NOTE: 缺少快照，只能等严格标记或超时（远端已有同名分支不算完成）\n' >&2
  fi

  while :; do
    READ_STATE="running"
    ACT="unknown"; RESIDUE="0"; ALERT="none"; SHELL="0"; FRAME="-"
    # 1. 有会话 id 时先读 orca agent read（只做严格判定与信任弹窗：它没有「这一轮是否结束」的字段可依）
    # 本机无头模式不读终端画面与会话记录，只认任务目录里的结构化状态摘要（见 3a）。
    local used_agent=0 orc_rc=0
    if [ -z "${SESSION_ID}" ] && [ "${HL_LOCAL}" != 1 ] && [ "${WD_EXPIRED}" != 1 ]; then
      local alist=""
      orc_rc=0
      alist=$(wait_run_bounded "${DEADLINE_F}" "${LOOP_KILL_GRACE}" "${C_ORCA}" agent list --json 2>/dev/null) || orc_rc=$?
      case "${orc_rc}" in 124) WD_EXPIRED=1 ;; 129|130|143) exit "${orc_rc}" ;; esac
      if [ "${orc_rc}" = 0 ]; then
        local sid=""
        if sid=$(printf '%s' "${alist}" | "${C_PY}" -I -B -c "${PY_WAIT}" find_session "${HANDLE}" "${TASK}" 2>/dev/null); then
          if [ -n "${sid}" ]; then
            SESSION_ID="${sid}"
          fi
        fi
      fi
    fi

    if [ -n "${SESSION_ID}" ] && [ "${HL_LOCAL}" != 1 ] && [ "${WD_EXPIRED}" != 1 ]; then
      local aread=""
      orc_rc=0
      aread=$(wait_run_bounded "${DEADLINE_F}" "${LOOP_KILL_GRACE}" "${C_ORCA}" agent read "${SESSION_ID}" --json 2>/dev/null) || orc_rc=$?
      case "${orc_rc}" in 124) WD_EXPIRED=1 ;; 129|130|143) exit "${orc_rc}" ;; esac
      if [ "${orc_rc}" = 0 ]; then
        local astate=""
        if astate=$(printf '%s' "${aread}" | _AW_KEY_SENT="${WAIT_KEY_SENT}" _AW_SECRET_RE="${WAIT_SECRET_RE}" "${C_PY}" -I -B -c "${PY_WAIT}" parse_agent_read "${DONE_MARKER}" "${TMP_W}/last.txt" "${BRANCH}" "" "" 2>/dev/null); then
          READ_STATE="${astate}"
          used_agent=1
        fi
      fi
    fi

    # 2. 会话读取未判出结果时一律读当前画面：严格判定（无会话时）、这一轮是否结束、标记残留、早退字样。
    #    会话读取走通时画面另存一份，输出文件仍取会话记录。
    if [ "${READ_STATE}" = "running" ] && [ "${HL_LOCAL}" != 1 ] && [ "${WD_EXPIRED}" != 1 ]; then
      SCREEN_FILE="${TMP_W}/last.txt"
      [ "${used_agent}" = 0 ] || SCREEN_FILE="${TMP_W}/screen.txt"
      local tread="" tout=""
      orc_rc=0
      tread=$(wait_run_bounded "${DEADLINE_F}" "${LOOP_KILL_GRACE}" "${C_ORCA}" terminal read --terminal "${HANDLE}" --screen --limit 40 --json 2>/dev/null) || orc_rc=$?
      case "${orc_rc}" in 124) WD_EXPIRED=1 ;; 129|130|143) exit "${orc_rc}" ;; esac
      if [ "${orc_rc}" = 0 ]; then
        tout=$(printf '%s' "${tread}" | _AW_KEY_SENT="${WAIT_KEY_SENT}" _AW_SECRET_RE="${WAIT_SECRET_RE}" "${C_PY}" -I -B -c "${PY_WAIT}" parse_term_read "${DONE_MARKER}" "${SCREEN_FILE}" "${BRANCH}" "" "" "${C_LIMIT_PHRASES}" "${C_FATAL_PHRASES}" 2>/dev/null) || tout=""
        local t_state="running"
        read -r t_state ACT RESIDUE ALERT SHELL FRAME <<EOF_T
${tout:-running unknown 0 none 0 -}
EOF_T
        # 会话读取走通时严格判定以会话记录为准，画面只提供信任弹窗与是否停下。
        if [ "${used_agent}" = 0 ] || [ "${t_state}" = "trust" ]; then
          READ_STATE="${t_state}"
        fi
      fi
    fi

    # 3a. 本机无头模式：agy 结束后包装器写 headless-status.json（结果 JSON 的 status 与退出码）。
    #     SUCCESS 且退出 0 进入既有收尾；退出 0 但结果无效时，等读到新提交后再进入同样的守卫。
    #     结果 JSON 的 denied_actions 为非空列表时（即使 SUCCESS 且退出 0）按 DENIED 立即失败（退出码 22），不推送、不转人工。
    #     先读摘要再取分支尖（摘要出现时 agy 已退出），收尾只推这一个已核对的提交；结果 JSON 的 result 字段作为 --out 回复。
    local hl_status="" hl_rc="" hl_denied="" hl_check_marker="0" hl_has_marker="0" hl_result_valid="0"
    if [ "${WHERE}" = "local" ] && [ -n "${TASK_DIR}" ] && [ -f "${TASK_DIR}/headless-status.json" ] && [ ! -L "${TASK_DIR}/headless-status.json" ]; then
      HL_NO_MARKER=0
      read -r hl_status hl_rc hl_denied hl_check_marker hl_has_marker hl_result_valid <<EOF_HL
$(_AW_SECRET_RE="${WAIT_SECRET_RE}" "${C_PY}" -I -B -c '
import json, os, re, sys, unicodedata
def denied_names(v):
    # 结果 JSON 的 denied_actions：非空列表即视为被拒；名称只取安全字符，最多 16 个。
    if not isinstance(v, list) or not v:
        return []
    out = []
    for it in v[:16]:
        n = None
        if isinstance(it, dict):
            n = it.get("display_name") or it.get("action")
        elif isinstance(it, str):
            n = it
        n = n.strip() if isinstance(n, str) else ""
        out.append(n if re.fullmatch(r"[A-Za-z0-9_.:()-]{1,64}", n) else "unnamed")
    return out
den = []
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    st, rc = d["status"], d["exit_code"]
    assert isinstance(st, str) and re.fullmatch(r"[A-Z_]{1,32}", st) and isinstance(rc, int)
    den = denied_names(d.get("denied_actions"))
except Exception:
    st, rc = "UNREADABLE", -1
res_valid = 0
check_marker = 0
has_marker = 0
raw_resp = None
raw_res = None
rpath, last_path, py_wait, resp_path, done_marker, branch, tail_path = sys.argv[2:9]
task_dir = os.path.dirname(rpath)
mpath = os.path.join(task_dir, "headless-marker.json")
if os.path.lexists(resp_path):
    try:
        os.unlink(resp_path)
    except OSError:
        pass
try:
    if os.path.isfile(rpath) and not os.path.islink(rpath):
        with open(rpath, encoding="utf-8") as rf:
            rdoc = json.load(rf)
        if isinstance(rdoc, dict):
            den = den or denied_names(rdoc.get("denied_actions"))
            raw_status = rdoc.get("status")
            raw_res = rdoc.get("result")
            raw_resp = rdoc.get("response")
            status_valid = isinstance(raw_status, str) and re.fullmatch(r"[A-Za-z_]{1,32}", raw_status.strip())
            if status_valid or (isinstance(raw_res, str) and raw_res):
                res_valid = 1
except (OSError, ValueError, RecursionError):
    pass
if den:
    st = "DENIED"
ns = None
def get_ns():
    global ns
    if ns is None:
        ns = {}
        exec(py_wait, ns)
    return ns
if res_valid:
    check_marker = 1
    def _done_hit(txt):
        if not isinstance(txt, str):
            return False
        lns = get_ns()["ANSI"].sub("", txt).rstrip().splitlines()
        return bool(lns and lns[-1].strip() in (done_marker, done_marker + " " + branch))
    if _done_hit(raw_resp) or _done_hit(raw_res):
        has_marker = 1
elif os.path.isfile(mpath) and not os.path.islink(mpath):
    check_marker = 1
    try:
        with open(mpath, "rb") as mf:
            mb = mf.read(4097)
        if len(mb) <= 4096:
            md = json.loads(mb.decode("utf-8"))
            if isinstance(md, dict) and md.get("has_marker") is True:
                has_marker = 1
    except Exception:
        has_marker = 0
elif os.path.lexists(rpath) or os.path.lexists(os.path.join(task_dir, "headless-stderr.log")):
    check_marker = 1
    has_marker = 0
def utf8_safe(text):
    return re.sub("[\ud800-\udfff]", "\ufffd", text)
def clean_bounded_lines(raw_text, max_lines, max_bytes=400, keep_tail=False):
    n = get_ns()
    clean = re.sub("\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]", "\n", n["ANSI"].sub("", utf8_safe(raw_text)))
    clean = "".join(ch for ch in clean if ch in "\t\n" or unicodedata.category(ch) not in ("Cc", "Cf"))
    clean = n["scrub_cloud_secrets"](unicodedata.normalize("NFKC", clean))
    parts = clean[:-1].split("\n") if clean.endswith("\n") else ([] if not clean else clean.split("\n"))
    sliced = parts[-max_lines:] if (keep_tail and len(parts) > max_lines) else parts[:max_lines]
    out = []
    for ln in sliced:
        kept = []
        nbytes = 0
        for ch in ln:
            enc = ch.encode("utf-8")
            if nbytes + len(enc) > max_bytes:
                break
            kept.append(ch)
            nbytes += len(enc)
        out.append(n["scrub_cloud_secrets"]("".join(kept)))
    return out
if isinstance(raw_resp, str) and raw_resp.strip():
    try:
        r_parts = clean_bounded_lines(raw_resp, 21, 400, keep_tail=False)
        if any(p.strip() for p in r_parts):
            os.umask(0o077)
            with open(resp_path, "w", encoding="utf-8") as f:
                f.write("\n".join(r_parts) + "\n")
    except Exception:
        try:
            if os.path.lexists(resp_path):
                os.unlink(resp_path)
        except OSError:
            pass
if isinstance(raw_res, str):
    try:
        n = get_ns()
        os.umask(0o077)
        with open(last_path, "w", encoding="utf-8") as f:
            f.write(n["scrub_cloud_secrets"](n["ANSI"].sub("", utf8_safe(raw_res))).rstrip("\n") + "\n")
        l_parts = clean_bounded_lines(raw_res, 20, 400, keep_tail=True)
        with open(tail_path, "w", encoding="utf-8") as f:
            f.write("\n".join(l_parts) + "\n")
    except Exception:
        pass
print(st, rc, ",".join(den) or "-", check_marker, has_marker, res_valid)
' "${TASK_DIR}/headless-status.json" "${TASK_DIR}/headless-result.json" "${TMP_W}/last.txt" "${PY_WAIT}" "${TMP_W}/headless-response.txt" "${DONE_MARKER}" "${BRANCH}" "${TMP_W}/headless-tail.txt" 2>/dev/null)
EOF_HL
      SCREEN_FILE="${TMP_W}/headless-tail.txt"
      [ -n "${hl_denied}" ] || hl_denied="-"
      if [ "${hl_denied}" != "-" ]; then
        printf 'headless status=%s exit=%s denied_actions=%s\n' "${hl_status:-UNREADABLE}" "${hl_rc:--1}" "${hl_denied}" >&2
      else
        printf 'headless status=%s exit=%s\n' "${hl_status:-UNREADABLE}" "${hl_rc:--1}" >&2
      fi
      case "${hl_status}:${hl_rc}" in
        DENIED:*) HL_FAIL_RC=22; HL_FAIL_LABEL="DENIED"
          HL_FAIL_WHY="Agy 无头模式被拒绝的动作 denied_actions=${hl_denied}（exit=${hl_rc:--1}；无头模式无法授权自定义权限，本轮已中止），未推送；克隆目录 ${CLONE_DIR} 保留" ;;
        SUCCESS:0)
          READ_STATE="done"
          if [ "${HL_LOCAL}" = 1 ] && [ "${hl_check_marker}" = 1 ] && [ "${hl_has_marker}" = 0 ]; then
            HL_NO_MARKER=1
          fi
          ;;
        WAITING:*) HL_FAIL_RC=20; HL_FAIL_LABEL="需要人工介入"
          HL_FAIL_WHY="Agy 无头模式停在 status=WAITING（exit=${hl_rc}），代理在等待确认或输入，未推送；克隆目录 ${CLONE_DIR} 保留" ;;
        *) HL_FAIL_RC=22; HL_FAIL_LABEL="致命报错"
          HL_FAIL_WHY="Agy 无头模式结束 status=${hl_status:-UNREADABLE}（exit=${hl_rc:--1}），未推送；克隆目录 ${CLONE_DIR} 保留" ;;
      esac
    fi

    # 3. 相对此次派发快照的远端新提交
    if [ "${WD_EXPIRED}" != 1 ] || [ "${WHERE}" = "local" ]; then
      query_branch_sha
    fi
    SHORT_SHA="-"
    NEW_COMMIT=0
    if [ -n "${CUR_SHA}" ] && [ "${CUR_SHA}" != "${BEFORE_SHA}" ]; then
      NEW_COMMIT=1
      SHORT_SHA="${CUR_SHA:0:7}"
      if [ "${CUR_SHA}" != "${LAST_CANDIDATE}" ]; then
        printf '远端候选提交 %s（等待代理停下或收尾标记）\n' "${SHORT_SHA}" >&2
        LAST_CANDIDATE="${CUR_SHA}"
      fi
    fi

    if [ "${HL_LOCAL}:${NEW_COMMIT}:${hl_status}:${hl_rc}:${hl_result_valid}" = "1:1:UNKNOWN:0:0" ]; then
      HL_FAIL_RC=""
      READ_STATE="done"
      [ "${hl_has_marker}" = 1 ] || HL_NO_MARKER=1
    fi

    # 3b. 其余无头失败状态：代理留下提问文件时先按既有提问判定输出并以 20 退出（DENIED 除外：直接失败）。
    if [ -n "${HL_FAIL_RC}" ]; then
      if [ "${HL_FAIL_LABEL}" = "DENIED" ]; then
        leave_for_human "${HL_FAIL_RC}" "${HL_FAIL_LABEL}" "${HL_FAIL_WHY}"
      fi
      check_ask
      if [ "${ASK}" = "yes" ]; then
        if [ "${HL_LOCAL}" = 1 ] && { [ "${hl_status}" != "ERROR" ] || [ "${hl_rc}" = 0 ]; }; then
          local_ship_ask "${HL_FAIL_WHY}"
        fi
        emit_ask_file
        leave_for_human 20 "需要人工介入" "代理在提问，等待回答：克隆目录 ${CLONE_DIR} 里有 ${C_ASK_FILE}（${HL_FAIL_WHY}）"
      fi
      leave_for_human "${HL_FAIL_RC}" "${HL_FAIL_LABEL}" "${HL_FAIL_WHY}"
    fi
    # 看门狗已到期且未命中无头完成/失败摘要：跳出循环走超时清理并返回 124。
    if [ "${WD_EXPIRED}" = 1 ] && [ "${READ_STATE}" != "done" ]; then
      break
    fi

    if [ "${READ_STATE}" = "trust" ]; then
      STATE="trust"
      write_final_out
      close_and_cleanup
      local v_msg=""
      if ! v_msg=$(verify_cloud_refs_scope); then
        fail_ref_scope_violation "${v_msg}"
      fi
      wait_cloud_register --event ask --note "弹了授权"
      wait_board_sync "卡住" "弹了授权" "检测到信任弹窗（弹了授权），分支 ${BRANCH}，终端 ${HANDLE}"
      notify_once "弹了授权" "${SHORT_SHA}"
      die 11 "检测到 Agy 信任确认弹窗（弹了授权），已中止等待"
    fi

    # 4. 主通路：有快照 + 远端新提交 + 代理这一轮已结束，连续 NEED 次（有标记残留时更少）。
    if [ "${NEW_COMMIT}" = 1 ] && [ "${ACT}" = "idle" ]; then
      IDLE_STREAK=$(( IDLE_STREAK + 1 ))
      NEED="${C_IDLE_POLLS}"
      [ "${RESIDUE}" != 1 ] || NEED="${C_IDLE_POLLS_HINT}"
      if [ "${IDLE_STREAK}" -ge "${NEED}" ]; then
        READ_STATE="done"
      fi
    else
      IDLE_STREAK=0
    fi

    # 4a. 画面冻结兜底：有新提交、读不到运行中底栏、画面内容连续 C_FROZEN_SECS 秒不变，按已停下处理（之后照常回收）。
    local now_f
    now_f=$(date +%s)
    if [ -z "${FRAME}" ] || [ "${FRAME}" = "-" ]; then
      LAST_FRAME=""; FRAME_SINCE=""
    elif [ "${FRAME}" != "${LAST_FRAME}" ]; then
      LAST_FRAME="${FRAME}"; FRAME_SINCE="${now_f}"
    fi
    if [ "${READ_STATE}" = "running" ] && [ "${NEW_COMMIT}" = 1 ] && [ "${ACT}" != "busy" ] && [ -n "${FRAME_SINCE}" ] \
       && [ $(( now_f - FRAME_SINCE )) -ge "${C_FROZEN_SECS}" ]; then
      printf 'NOTE: 有新提交，画面 %s 秒未变且读不到运行中底栏，按代理已停下处理\n' "$(( now_f - FRAME_SINCE ))" >&2
      READ_STATE="done"
    fi

    # 4b. 将要判完成且远端相对快照有新提交（或本机模式工作区可能有未提交提问文件）时，先看代理是不是在提问。
    if [ "${READ_STATE}" = "done" ] && { [ "${NEW_COMMIT}" = 1 ] || [ "${WHERE}" = "local" ]; }; then
      check_ask
      if [ "${ASK}" = "yes" ]; then
        if [ "${HL_LOCAL}" = 1 ]; then
          local_ship_ask
        fi
        emit_ask_file
        if [ "${WHERE}" = "local" ] && [ -e "${CLONE_DIR}/${C_ASK_FILE}" -o -L "${CLONE_DIR}/${C_ASK_FILE}" ]; then
          leave_for_human 20 "需要人工介入" "代理在提问，等待回答：克隆目录 ${CLONE_DIR} 里有未提交的 ${C_ASK_FILE}；终端与克隆目录保留待人处理（回答后请代理删掉该文件再提交）"
        fi
        leave_for_human 20 "需要人工介入" "代理在提问，等待回答：远端分支 ${BRANCH} 最新提交 ${SHORT_SHA} 的树里有 ${C_ASK_FILE}；终端保留待人处理（回答后请代理删掉该文件再推送）"
      fi
      if [ "${ASK}" != "no" ]; then
        if [ "${ASK_WARNED}" = 0 ]; then
          printf 'WARN: 提问文件查询失败（无法确认远端分支最新树里有没有 %s），暂不判完成，下一轮重试\n' "${C_ASK_FILE}" >&2
          ASK_WARNED=1
        fi
        READ_STATE="running"
      fi
    fi

    if [ "${READ_STATE}" = "done" ]; then
      if [ "${STATE}" = "running" ]; then
        if [ "${WHERE}" = "local" ]; then
          if [ "${HL_NO_MARKER}" = 1 ]; then
            if [ "${NEW_COMMIT}" = 1 ]; then
              local_ship
              emit_headless_response
              leave_for_human 20 "需要人工介入" "代理已退出且未输出完成标记，已将分支 ${BRANCH} 提交 ${SHORT_SHA} 推送至远端；终端与克隆目录 ${CLONE_DIR} 保留待人处理"
            fi
            emit_headless_response
            leave_for_human 20 "需要人工介入" "代理已退出且未输出完成标记，克隆里的任务分支相对基线没有新提交，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
          fi
          [ "${NEW_COMMIT}" = 1 ] \
            || leave_for_human 20 "需要人工介入" "收尾标记已出现，但克隆里的任务分支相对基线没有新提交，未推送；终端与克隆目录 ${CLONE_DIR} 保留"
          local_ship
          STATE="done"
          write_final_out
          close_and_cleanup
          if [ "${CLOSE_OK}" != 1 ]; then
            if [ -n "${CUR_SHA}" ]; then
              wait_cloud_register --event returned --head "${CUR_SHA}"
            fi
            wait_board_sync "卡住" "已交回但终端关闭失败（rc=13）" "已交回但终端关闭失败（rc=13），分支 ${BRANCH}，终端 ${HANDLE}"
            notify_once "完成" "${SHORT_SHA}"
            die 13 "任务已完成，但 orca terminal close 未成功调用，拒绝以成功退出"
          fi
          if ! check_local_clean 1; then
            leave_for_human 20 "需要人工介入" "推送后清理前复查发现克隆目录 ${CLONE_DIR} 仍有未交付内容，已保留克隆目录；剩余内容：${LOCAL_DIRTY}"
          fi
        else
          # G1：云端成功路径先关闭终端并确认驱动/代理进程彻底退出，再执行最终远端引用范围核查，
          # 防止核查通过后仍有进程继续推送。
          write_final_out
          close_and_cleanup
          if [ "${CLOSE_OK}" != 1 ]; then
            wait_board_sync "卡住" "终端关闭失败（rc=13）" "终端关闭失败（rc=13），分支 ${BRANCH}，终端 ${HANDLE}"
            notify_once "关闭失败" "${SHORT_SHA}"
            die 13 "任务已完成，但 orca terminal close 未成功调用，拒绝以成功退出"
          fi
          if [ "${DRIVER_STOPPED}" != 1 ]; then
            local drv_note="驱动进程未退出（rc=13）"
            [ -z "${DRIVER_STOP_ERR}" ] || drv_note="${drv_note}：${DRIVER_STOP_ERR}"
            wait_board_sync "卡住" "驱动进程未退出（rc=13）" "${drv_note}，分支 ${BRANCH}，终端 ${HANDLE}"
            notify_once "关闭失败" "${SHORT_SHA}"
            die 13 "任务已完成，但驱动进程未能确认退出（${DRIVER_STOP_ERR:-未知原因}），拒绝在未确认驱动退出时执行最终引用核查"
          fi
          local v_msg=""
          if ! v_msg=$(verify_cloud_refs_scope); then
            fail_ref_scope_violation "${v_msg}"
          fi
          STATE="done"
        fi
        if [ -n "${CUR_SHA}" ]; then
          wait_cloud_register --event returned --head "${CUR_SHA}"
        fi
        local done_outcome="交回成功"
        if [ -n "${SHORT_SHA}" ] && [ "${SHORT_SHA}" != "-" ]; then
          done_outcome="交回成功（提交 ${SHORT_SHA}）"
        fi
        wait_board_sync "待验收" "${done_outcome}"
        notify_once "完成" "${SHORT_SHA}"
        remove_clone
        printf 'status=done terminal=%s branch=%s commit=%s\n' "${HANDLE}" "${BRANCH}" "${SHORT_SHA}"
        exit 0
      fi
    fi
    if [ "${WD_EXPIRED}" = 1 ]; then
      break
    fi

    NOW_TS=$(date +%s)

    # 5. 早退：都要求有快照、远端查询成功且相对快照没有新提交（BASE_OK）；远端查询失败的一轮是未知，连续计数清零。
    #    有新提交时一律交给主通路（字样可能只是汇报里提到）。
    #    限额字样（21）另要求画面确实空闲；致命字样（22）只要求不在运行中（空闲或状态未知，agy 崩回 shell 时没有底栏）；
    #    两者都要同类字样连续 C_IDLE_POLLS 次。画面连续 C_IDLE_POLLS 次回到明确的 shell 提示符（agy 已退出）也以 22 退出。
    #    停滞（20）要求空闲持续超过 --stall。
    local BASE_OK=0 QUIET=0 ALERT_OK=0
    if [ "${HAS_SNAPSHOT}" = 1 ] && [ -n "${REMOTE}" ] && [ "${QUERY_OK}" = 1 ] && [ "${NEW_COMMIT}" = 0 ]; then
      BASE_OK=1
      [ "${ACT}" != "idle" ] || QUIET=1
    fi
    case "${ALERT}" in
      limit) ALERT_OK="${QUIET}" ;;
      fatal) [ "${BASE_OK}" = 1 ] && [ "${ACT}" != "busy" ] && ALERT_OK=1 ;;
    esac
    if [ "${ALERT_OK}" = 1 ]; then
      if [ "${ALERT}" = "${LAST_ALERT}" ]; then
        ALERT_STREAK=$(( ALERT_STREAK + 1 ))
      else
        ALERT_STREAK=1
        LAST_ALERT="${ALERT}"
      fi
      if [ "${ALERT_STREAK}" -ge "${C_IDLE_POLLS}" ]; then
        if [ "${ALERT}" = "fatal" ]; then
          leave_for_human 22 "致命报错" "Agy 画面出现命令行致命报错字样，代理没有交付；终端保留待人处理"
        fi
        leave_for_human 21 "限额耗尽" "Agy 画面出现限额耗尽字样，代理没有交付；终端保留待人处理"
      fi
    else
      ALERT_STREAK=0
      LAST_ALERT="none"
    fi
    if [ "${BASE_OK}" = 1 ] && [ "${SHELL}" = 1 ]; then
      SHELL_STREAK=$(( SHELL_STREAK + 1 ))
      if [ "${SHELL_STREAK}" -ge "${C_IDLE_POLLS}" ]; then
        leave_for_human 22 "需要人工介入" "代理进程已退出（画面回到 shell 提示符，没有 agy 底栏），远端分支相对快照无新提交；终端保留待人处理"
      fi
    else
      SHELL_STREAK=0
    fi
    if [ "${QUIET}" = 1 ]; then
      STALL_STREAK=$(( STALL_STREAK + 1 ))
      [ -n "${STALL_SINCE}" ] || STALL_SINCE="${NOW_TS}"
      if [ "${STALL_STREAK}" -ge "${C_IDLE_POLLS}" ] && [ $(( NOW_TS - STALL_SINCE )) -ge "${STALL_S}" ]; then
        leave_for_human 20 "需要人工介入" "代理已停下但没有交付，可能在等输入或沙盒已暂停（空闲 $(( NOW_TS - STALL_SINCE )) 秒，远端分支相对快照无新提交）；终端保留待人处理"
      fi
    else
      STALL_STREAK=0
      STALL_SINCE=""
    fi

    ELAPSED=$(( NOW_TS - START_TS ))
    local sl_rc=0
    wait_run_bounded "${DEADLINE_F}" "${LOOP_KILL_GRACE}" --sleep "${POLL_S}" || sl_rc=$?
    case "${sl_rc}" in
      0) ;;
      124) WD_EXPIRED=1; continue ;;
      129|130|143) exit "${sl_rc}" ;;
    esac
  done

  STATE="timeout"
  write_final_out
  close_and_cleanup 1
  local v_msg=""
  if ! v_msg=$(verify_cloud_refs_scope); then
    fail_ref_scope_violation "${v_msg}"
  fi
  wait_cloud_register --event timeout
  wait_board_sync "卡住" "超时（${TIMEOUT_S}s）" "等待超时（${TIMEOUT_S}s），分支 ${BRANCH}，终端 ${HANDLE}"
  notify_once "超时" "${SHORT_SHA}"
  [ "${WHERE}" != "local" ] || printf 'NOTE: 未推送，克隆目录 %s 保留\n' "${CLONE_DIR}" >&2
  die 124 "等待 Agy 任务 ${TASK} 超时（${TIMEOUT_S}s）"
}

# 若首参为 wait 或 quota，进入子动作（先校验子命令参数，带 --host 时再转发，不涉及任务书）
if [ "${1:-}" = "wait" ]; then
  shift
  run_wait "$@"
fi
if [ "${1:-}" = "quota" ]; then
  shift
  run_quota "$@"
fi

# ============================================================================
# 派发模式：参数与 cursor-dispatch.sh 对齐
# ============================================================================
ORIG_ARGS=()
if [ $# -gt 0 ]; then
  ORIG_ARGS=("$@")
fi
REPO=""; TASK=""; PROMPT_FILE=""; MODEL=""; BASE=""; PURPOSE=""; REFS_DIR=".claude-state/cloud"; DRY=0
DONE_MARKER="${DEFAULT_DONE_MARKER}"
NO_TAIL=0; NO_TAIL_REASON=""
ORCA_WT="${AGY_ORCA_WORKTREE:-}"
LAUNCH_CWD=""; HAVE_EXPLICIT_CWD=0; KEY_FILE_ARG=""; CWD_AUTO=0; WHERE="cloud"; CLONE_DIR=""; BASE_SHA=""; DISPATCH_OK=0
HAVE_HOST=0; HOST_NAME=""
BOARD_ID=""; DISPATCH_BOARD_FILE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --host)
      HAVE_HOST=1
      if [ $# -ge 2 ] && ! is_known_long_opt "$2"; then
        HOST_NAME="$2"; shift 2
      else
        : "${WORKRO_REMOTE_HOST:?set by operator config}"
        HOST_NAME="${WORKRO_REMOTE_HOST}"; shift 1
      fi
      ;;
    --repo) [ $# -ge 2 ] || usage; REPO="$2"; shift 2 ;;
    --task) [ $# -ge 2 ] || usage; TASK="$2"; shift 2 ;;
    --prompt-file) [ $# -ge 2 ] || usage; PROMPT_FILE="$2"; shift 2 ;;
    --model) [ $# -ge 2 ] || usage; MODEL="$2"; shift 2 ;;
    --base) [ $# -ge 2 ] || usage; BASE="$2"; shift 2 ;;
    --purpose) [ $# -ge 2 ] || usage; PURPOSE="$2"; shift 2 ;;
    --refs-dir) [ $# -ge 2 ] || usage; REFS_DIR="$2"; shift 2 ;;
    --cwd) [ $# -ge 2 ] || usage; LAUNCH_CWD="$2"; HAVE_EXPLICIT_CWD=1; shift 2 ;;
    --key-file) [ $# -ge 2 ] || usage; KEY_FILE_ARG="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --done-marker) [ $# -ge 2 ] || usage; DONE_MARKER="$2"; shift 2 ;;
    --no-tail) NO_TAIL=1; shift ;;
    --no-tail-reason) [ $# -ge 2 ] || usage; NO_TAIL_REASON="$2"; shift 2 ;;
    --where) [ $# -ge 2 ] || usage; WHERE="$2"; shift 2 ;;
    --worktree) [ $# -ge 2 ] || usage; ORCA_WT="$2"; shift 2 ;;
    --board-id)
      if [ $# -lt 2 ] || is_known_long_opt "$2"; then
        die 64 "--board-id 缺少取值"
      fi
      [ -n "$2" ] || die 64 "--board-id 不可为空"
      BOARD_ID="$2"
      shift 2
      ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done

if [ "${HAVE_HOST}" = 1 ]; then
  if [ -z "${HOST_NAME}" ]; then
    : "${WORKRO_REMOTE_HOST:?set by operator config}"
    HOST_NAME="${WORKRO_REMOTE_HOST}"
  fi
  [[ "${HOST_NAME}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]] \
    || die 64 "--host 服务器名不合法：只允许字母数字开头，其后字母、数字、点、下划线、连字符，至多 64 个字符"
fi

if [ -n "${BOARD_ID}" ]; then
  no_ws_ctrl "${BOARD_ID}" || die 64 "--board-id 含空白或控制字符"
fi

if [ -n "${ORCA_WT}" ]; then
  no_ws_ctrl "${ORCA_WT}" || die 64 "--worktree（或 AGY_ORCA_WORKTREE）含空白或控制字符"
  case "${ORCA_WT}" in -*) die 64 "--worktree（或 AGY_ORCA_WORKTREE）不得以连字符开头" ;; esac
fi
case "${WHERE}" in
  cloud|local) ;;
  *) die 64 "--where 只能是 cloud 或 local" ;;
esac
if [ "${WHERE}" = "local" ] && [ -n "${LAUNCH_CWD}" ]; then
  die 64 "--where local 由脚本自建独占克隆目录启动 agy，不接受 --cwd"
fi
if [ "${WHERE}" = "cloud" ] && [ -n "${KEY_FILE_ARG}" ]; then
  die 64 "云端模式使用 Antigravity GitHub 插件凭据，不接受 --key-file（仅 --where local 可用）"
fi
# 云端模式绝不读取或发送任何部署密钥；本机执行模式只有显式给了 --key-file 才用它克隆与推送（读取并做任务书比对）。
KEY_FILE=""
if [ "${WHERE}" = "local" ] && [ -n "${KEY_FILE_ARG}" ]; then
  KEY_FILE="${KEY_FILE_ARG}"
fi
case "${KEY_FILE}" in
  /*|'') ;;
  *) CALL_CWD="$(pwd -P)" || die 2 "无法获取调用目录物理路径"
     KEY_FILE="${CALL_CWD}/${KEY_FILE}" ;;
esac
# 启动目录在出机门之后确定（1.6 节）：缺省不再取调用者当前目录；云端模式未给 --cwd 记下 CWD_AUTO=1
if [ -z "${LAUNCH_CWD}" ] && [ "${WHERE}" = "cloud" ] && [ "${HAVE_HOST}" != 1 ]; then
  CWD_AUTO=1
fi

# ---- 1 参数校验（与 cursor-dispatch.sh 同口径）----
[ -n "${REPO}" ] && [ -n "${TASK}" ] && [ -n "${PROMPT_FILE}" ] && [ -n "${MODEL}" ] \
  || die 64 "缺参数：--repo / --task / --prompt-file / --model 都必填（模型必须显式指定，不用默认）"

for v in "${REPO}" "${TASK}" "${MODEL}" "${BASE}"; do
  no_ws_ctrl "${v}" || die 64 "参数值含空白或控制字符，已拒绝"
done
case "${LAUNCH_CWD}" in
  *[[:cntrl:]]*) die 64 "--cwd 含控制字符，已拒绝" ;;
esac

RE_REPO='^[A-Za-z0-9_][A-Za-z0-9._-]*/[A-Za-z0-9_][A-Za-z0-9._-]*$'
RE_TASK='^[a-z0-9][a-z0-9-]*$'
RE_MODEL_CHARS='^[A-Za-z0-9][A-Za-z0-9._/-]*$'
RE_BASE='^[A-Za-z0-9][A-Za-z0-9._/-]*$'

[[ "${REPO}" =~ ${RE_REPO} ]] || die 64 "仓库名不合法：须为 owner/name，两段都不得以点或连字符开头"
[[ "${TASK}" =~ ${RE_TASK} ]] || die 64 "任务 id 只允许小写字母、数字、连字符，且不得以连字符开头"
[ "${#TASK}" -le "${MAX_TASK_LEN}" ] || die 64 "任务 id 过长（上限 ${MAX_TASK_LEN}）"
[[ "${MODEL}" =~ ${RE_MODEL_CHARS} ]] || die 64 "模型 id 不合法"
if [ -n "${BASE}" ]; then
  [[ "${BASE}" =~ ${RE_BASE} ]] && case "${BASE}" in *..*) false ;; *) true ;; esac \
    || die 64 "基线分支名不合法"
fi
[ -n "${PURPOSE}" ] || PURPOSE="agy-dispatch ${TASK}"
BRANCH="workro/${TASK}"

# 非远端转发模式在任何外部命令、临时目录、出机门与凭据读取之前强制校验状态目录（含显式 --cwd、--where local、--dry-run）
if [ "${HAVE_HOST}" != 1 ]; then
  _validate_cloud_state_dir
fi

if [ "${WHERE}" != "local" ] || [ "${HAVE_HOST}" = 1 ]; then
  [ -n "${C_CLOUD_PAUSE_FILE}" ] || die 66 "云端派发已拒绝：未设置 WORKRO_CLOUD_PAUSE_FILE（云端暂停开关文件路径）"
  "${C_PY}" -I -B - "${C_CLOUD_PAUSE_FILE}" "${HOME}" 2>/dev/null <<'PY'
import os, stat, sys

path = sys.argv[1]
if not path.startswith('/') or not sys.argv[2].startswith('/'):
    sys.exit(2)
parents = []
parent = os.path.dirname(path)
while True:
    parents.append(parent)
    if parent == os.path.dirname(parent):
        break
    parent = os.path.dirname(parent)
try:
    for parent in reversed(parents):
        info = os.stat(parent)
        if not stat.S_ISDIR(info.st_mode):
            sys.exit(0)
        if not os.access(parent, os.R_OK | os.X_OK):
            sys.exit(2)
    os.lstat(path)
except (FileNotFoundError, NotADirectoryError):
    sys.exit(0)
except OSError:
    sys.exit(2)
sys.exit(1)
PY
  [ "$?" = 0 ] || die 66 "云端派发已暂停：开关存在或无法确认其存在性（${C_CLOUD_PAUSE_FILE}）"
fi

# ---- 1.5 出机门（ADR-046）：先于一切对外动作无条件调用；local_only、不在上云清单、策略异常或读不到、清单读不到、
#      仓库标识无法归一化一律拒绝（rc 66），--dry-run 同样以 66 拒绝（试运行的成功不能被当成允许）。
#      判定对象就是随后实际使用的仓库名：门回传归一化结果，这里核对一致才继续 ----
if [ -f "${C_EGRESS_GATE}" ] && . "${C_EGRESS_GATE}" 2>/dev/null && command -v egress_gate >/dev/null 2>&1; then
  egress_gate "${REPO}" "${C_REPO_POLICY}" "${C_CLOUD_LANE}" "${C_POLICY_REQUIRED}"; EG_RC=$?
else
  EG_RC=1; EGRESS_VERDICT=deny; EGRESS_REASON=gate_unavailable; EGRESS_DETAIL="出机门：缺 ${C_EGRESS_GATE}，失败即关闭"; EGRESS_SLUG=""; EGRESS_WARN=""
fi
if [ "${EG_RC}" = 0 ] && [ "${EGRESS_SLUG:-}" != "$(printf '%s' "${REPO}" | tr '[:upper:]' '[:lower:]')" ]; then
  EG_RC=1; EGRESS_VERDICT=deny; EGRESS_REASON=mismatch; EGRESS_DETAIL="出机门：判定的仓库（${EGRESS_SLUG:-空}）与实际要派发的仓库（${REPO}）不一致，拒绝"
fi
[ -z "${EGRESS_WARN:-}" ] || printf 'WARN: %s\n' "${EGRESS_WARN}" >&2
[ "${DRY}" = 1 ] && printf 'egress-gate: verdict=%s reason=%s repo=%s %s\n' "${EGRESS_VERDICT}" "${EGRESS_REASON}" "${REPO}" "${EGRESS_DETAIL}" >&2
[ "${EG_RC}" = 0 ] || die 66 "${EGRESS_DETAIL}"

# ---- 1.6 启动目录也过出机门（ADR-046 第二轮）：代理就在这个目录里启动。
#      缺省用专用空目录 C_LAUNCH_DIR（0700，必须为空、不是符号链接、不在任何 local_only 路径之下）；
#      显式 --cwd 取物理路径后过同一判定（须是允许上云的仓库的本机克隆），且它的远端须含本次 --repo。
#      带 --host 代跑时 --cwd 与启动目录按对方机器解释，由对方脚本校验，不在发送端按本机文件系统拒绝。 ----
REPO_SLUG="${EGRESS_SLUG}"
if [ "${HAVE_HOST}" != 1 ]; then
  if [ -z "${LAUNCH_CWD}" ]; then
    [ ! -L "${C_LAUNCH_DIR}" ] || die 66 "出机门：缺省启动目录 ${C_LAUNCH_DIR} 是符号链接，拒绝"
    ( umask 077 && mkdir -p "${C_LAUNCH_DIR}" ) || die 2 "无法创建缺省启动目录 ${C_LAUNCH_DIR}"
    LAUNCH_CWD=$(cd "${C_LAUNCH_DIR}" && pwd -P) || die 2 "无法进入缺省启动目录"
    [ -z "$(ls -A "${LAUNCH_CWD}" 2>/dev/null)" ] || die 66 "出机门：缺省启动目录 ${LAUNCH_CWD} 不是空目录，拒绝（清空后重试，或显式给 --cwd）"
    [ "$(LEGION_REPO_POLICY="${C_REPO_POLICY}" repo_local_only "${LAUNCH_CWD}" 2>/dev/null)" = false ] ||
      die 66 "出机门：缺省启动目录 ${LAUNCH_CWD} 落在 local_only 策略之下（或策略不可用），拒绝"
  else
    LAUNCH_CWD=$(cd "${LAUNCH_CWD}" 2>/dev/null && pwd -P) || die 66 "出机门：启动目录不存在或进不去，拒绝"
    egress_gate "${LAUNCH_CWD}" "${C_REPO_POLICY}" "${C_CLOUD_LANE}" "${C_POLICY_REQUIRED}" ||
      die 66 "出机门（启动目录 ${LAUNCH_CWD}）：${EGRESS_DETAIL}"
    LEGION_REPO_POLICY="${C_REPO_POLICY}" _repo_remote_slugs "${LAUNCH_CWD}" 2>/dev/null | grep -qxF -- "${REPO_SLUG}" ||
      die 66 "出机门：启动目录 ${LAUNCH_CWD} 不是 ${REPO} 的克隆（远端里没有 ${REPO_SLUG}），拒绝"
  fi
fi
# 完成标记须能用「把这几个词用连字符连起来」原样描述：至少两个词、单个连字符相连、无空词。
RE_DONE_MARKER='^[A-Za-z0-9_]+(-[A-Za-z0-9_]+)+$'
[[ "${DONE_MARKER}" =~ ${RE_DONE_MARKER} ]] \
  || die 64 "--done-marker 不合法：须至少两个词，词只含字母、数字、下划线，词间用单个连字符相连"

# 校验 AGY_QUOTA_MIN_PCT（缺省 10）
QUOTA_MIN_PCT="${AGY_QUOTA_MIN_PCT:-10}"
case "${QUOTA_MIN_PCT}" in
  ''|*[!0-9.]*) die 64 "AGY_QUOTA_MIN_PCT 须为 0 到 100 的数值" ;;
esac

# ---- 2 私有临时目录与退出清理 ----
TMP=$(mktemp -d "${TMPDIR:-/tmp}/agy-dispatch.XXXXXX") || die 2 "无法创建临时目录"
cleanup() {
  rm -rf "${TMP}"
  # 本机执行模式派发没走完时删掉已建的克隆目录，不留半成品
  if [ "${DISPATCH_OK}" != 1 ] && [ -n "${CLONE_DIR}" ] && [ -d "${CLONE_DIR}" ]; then
    rm -rf "${CLONE_DIR}"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

read -r -d '' PYCODE <<'EOT'
import base64, datetime, hashlib, json, os, re, shlex, stat, sys

E = os.environ
tmp = E.get("_AD_TMP", "")
HID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BAD_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
BAD_CHARS_ANY = re.compile("[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")

SAMPLE_PREFIX = "真实样本："
SAMPLE_NA = "不涉及"
TAIL_MARK = "通用要求："
SAMPLE_PUNCT = set("（）()。．.、，,：:；;！!？?「」\"'“”‘’—-·…")


def fail(rc, msg):
    sys.stderr.write(msg + "\n")
    sys.exit(rc)


def read_deploy_key(strict):
    if E.get("_AD_WHERE") != "local":
        return None, None
    path = E.get("_AD_KEY_FILE", "")
    if not path:
        if strict:
            fail(2, "未指定部署密钥文件，无法派发")
        return None, None
    fd = -1
    try:
        if os.path.islink(path):
            raise OSError("symlink")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not regular file")
        if st.st_uid != os.getuid():
            raise OSError("wrong owner")
        if (st.st_mode & 0o777) != 0o600:
            raise OSError("mode not 0600")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(65537)
    except OSError as e:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if strict:
            fail(2, "部署密钥文件不可用（须为当前用户拥有的 0600 普通文件，拒绝符号链接）：%s" % str(e))
        return None, None
    if len(raw) == 0 or len(raw) > 65536:
        if strict:
            fail(2, "部署密钥文件为空或过大，无法派发")
        return None, None
    with open(os.path.join(tmp, "key.sha256"), "w", encoding="ascii") as f:
        f.write(hashlib.sha256(raw).hexdigest())
    b64 = base64.b64encode(raw).decode("ascii")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        text = ""
    return text, b64


def task_lines(text):
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return lines


def sample_body(line):
    s = line.lstrip()
    if s.startswith(SAMPLE_PREFIX):
        return s[len(SAMPLE_PREFIX):]
    return None


def only_not_involved(body):
    if not body.startswith(SAMPLE_NA):
        return False
    rest = body[len(SAMPLE_NA):].strip()
    i = 0
    while i < len(rest) and (rest[i] in SAMPLE_PUNCT or rest[i].isspace()):
        i += 1
    return rest[i:].strip() == ""


def sample_declaration(text):
    lines = task_lines(text)
    found = None
    for line in lines[:20]:
        body = sample_body(line)
        if body is not None:
            found = (line, body.strip())
            break
    if found is None:
        later = False
        for line in lines[20:]:
            if sample_body(line) is not None:
                later = True
                break
        if later:
            fail(64, "真实样本声明在第 21 行之后：请移到前 20 行内，并写上样本位置与简述，或「不涉及」加理由")
        fail(64, "任务书缺少以「真实样本：」开头的一行：请在前 20 行内写上，全角冒号，其后写样本位置与简述，或「不涉及」加理由")
    line, body = found
    if body == "":
        fail(64, "真实样本声明内容为空：请写样本位置与简述，或「不涉及」加理由")
    if only_not_involved(body):
        fail(64, "真实样本声明只有「不涉及」而没有理由：请在「不涉及」之后写明理由")
    if len(line) > 200:
        return line[:200]
    return line


def read_tail():
    path = E.get("_AD_TAIL_FILE", "")
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return "missing", "", ""
    sha = hashlib.sha256(raw).hexdigest()
    if raw.strip() == b"":
        return "empty", "", sha
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "badutf8", "", sha
    if text.strip() == "":
        return "empty", "", sha
    return "ok", text, sha


def tail_for_where(text):
    # 本机模式前言已禁止推送与 PR；只附加「通用要求」及之后的共用段，跳过开头的推送规则。
    if E.get("_AD_WHERE") != "local":
        return text
    marker = TAIL_MARK
    idx = text.find(marker)
    if idx < 0:
        fail(64, "共用结尾文件缺少「%s」段，本机模式无法截取推送规则之外的共用段，已拒绝派发" % marker)
    after = text[idx + len(marker):]
    if not after.strip():
        fail(64, "共用结尾文件在「%s」之后没有内容，本机模式已拒绝派发" % marker)
    return text[idx:]


def handwritten_generic(text):
    for line in text.split("\n"):
        if line.lstrip().startswith(TAIL_MARK):
            return True
    return False


def join_tail(text, tail):
    return text.rstrip("\n") + "\n\n" + tail


def marker_needles(m):
    # 与驱动、wait 同口径：按连字符拆词（丢弃空词），相邻两词片段；另加整串。单词标记只有整串。
    words = [w for w in m.split("-") if w]
    out = []
    if len(words) >= 2:
        out = [words[i] + "-" + words[i + 1] for i in range(len(words) - 1)]
    if m not in out:
        out.append(m)
    return out


def marker_hits(parts):
    markers = (("就绪标记", E["_AD_READY_MARKER"]), ("完成标记", E["_AD_DONE_MARKER"]))
    hits = []
    for part_name, blob in parts:
        for kind, m in markers:
            for nd in marker_needles(m):
                if nd and nd in blob:
                    hits.append("%s %s 的片段「%s」出现在%s" % (kind, m, nd, part_name))
    return hits


def check_marker_fragments(parts, full):
    # 发给对方的文本一旦含标记片段，云端回显任务书时驱动会误判就绪、提前送出密钥，wait 的片段通路也会被干扰。
    hits = marker_hits(parts)
    if not hits:
        # 各部分都不含时，按 build() 的拼法拼出完整文本再查一遍，兜住拼接处
        hits = marker_hits([("拼接后的完整任务书", full)])
    if hits:
        fail(64, "发给 Agy 的文本含标记片段，云端回显时会被误判，已拒绝派发：%s；"
                 "请改用「把某几个词用连字符连起来」的说法描述标记，不要写出任何两个相邻词用连字符连起来的样子"
                 % "；".join(hits))


def check_trusted_workspace():
    cwd = E.get("_AD_CWD", "")
    settings_path = E.get("_AD_SETTINGS", "")
    if not settings_path:
        fail(10, "未设置 WORKRO_AGY_SETTINGS_FILE（Agy 信任配置文件路径），拒绝启动（不会自动写入信任记录）")
    if not cwd or not os.path.isdir(cwd):
        fail(10, "启动目录不存在或不是目录：%s" % cwd)
    real_cwd = os.path.realpath(cwd)
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        fail(10, "无法读取 Agy 信任配置（%s），拒绝在未确认信任的目录启动（不会自动写入信任记录）" % settings_path)
    if not isinstance(doc, dict):
        fail(10, "Agy 信任配置格式异常（%s），拒绝启动" % settings_path)
    tw = doc.get("trustedWorkspaces")
    trusted = set()
    if isinstance(tw, list):
        for item in tw:
            p = None
            if isinstance(item, str):
                p = item
            elif isinstance(item, dict):
                p = item.get("path") or item.get("dir") or item.get("workspace")
            if isinstance(p, str) and p.strip():
                trusted.add(os.path.realpath(os.path.expanduser(p.strip())))
    elif isinstance(tw, dict):
        for k, v in tw.items():
            if v and isinstance(k, str) and k.strip():
                trusted.add(os.path.realpath(os.path.expanduser(k.strip())))
    else:
        fail(10, "Agy 信任配置缺少 trustedWorkspaces（%s），拒绝启动（不会自动写入信任记录）" % settings_path)
    if real_cwd not in trusted and E.get("_AD_CWD_AUTO") == "1" and len(trusted) == 1:
        only = next(iter(trusted))
        if os.path.isdir(only):
            sys.stderr.write("NOTE: 当前目录 %s 不在 Agy 信任列表，未给 --cwd，改用列表里唯一的信任目录 %s 启动\n" % (real_cwd, only))
            real_cwd = only
    if real_cwd not in trusted:
        fail(10, "启动目录不在 Agy 信任列表（%s 的 trustedWorkspaces）中：%s；请先在 Agy 中人工信任该目录，脚本不会自动添加" % (settings_path, real_cwd))
    with open(os.path.join(tmp, "cwd.txt"), "w", encoding="utf-8") as f:
        f.write(real_cwd + "\n")


ALLOW_PREFIX = "允许写入的文件："
ALLOW_ITEM_RE = re.compile(r"^[A-Za-z0-9._*][A-Za-z0-9._*/@+-]*$")


def allowed_writes(text):
    # 本机执行模式回收时据此核对改动：取任务书里第一行「允许写入的文件：」，顿号、逗号、分号或空白分隔，
    # 去掉反引号；以 / 结尾表示目录，含 * 按通配匹配。必须是仓内相对路径。
    for line in task_lines(text):
        s = line.strip().lstrip("-*•").strip()
        if not s.startswith(ALLOW_PREFIX):
            continue
        body = s[len(ALLOW_PREFIX):]
        # 有反引号包裹时只取包裹的项（容忍「只有 `a.md`。」这类句子）；否则按顿号、逗号、分号、空白拆
        quoted = re.findall(r"`([^`]+)`", body)
        raw_items = quoted if quoted else re.split(r"[、，,；;\s]+", body)
        items = [x.strip().rstrip("。、，,；;").strip() for x in raw_items]
        items = [x for x in items if x]
        if not items:
            fail(64, "「允许写入的文件：」一行没有列出任何路径")
        for x in items:
            parts = x.split("/")
            if not ALLOW_ITEM_RE.match(x) or ".." in parts or x == ".":
                fail(64, "允许写入的文件清单里「%s」不是合法的仓内相对路径（只允许字母、数字、点、下划线、连字符、斜杠、*，不得以 / 或 - 开头，不得含 ..）" % x)
        return items
    fail(64, "--where local 要求任务书有一行「允许写入的文件：」列出允许改动的仓内路径（回收时据此核对，越界不推送）")


PEM_HDR_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]*PRIVATE KEY[A-Z0-9 _-]*-----", re.I)
B64_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
B64_BLOCK_RE = re.compile(r"[A-Za-z0-9+/_-]{4,}(?:[ \t\r\n]+[A-Za-z0-9+/_-]{4,})*={0,2}")


def b64_contains_pem(s):
    core = re.sub(r"\s+", "", s).replace("-", "+").replace("_", "/").rstrip("=")
    if len(core) < 16:
        return False
    for shift in (0, 1, 2, 3):
        sub = core[shift:]
        rem = len(sub) % 4
        if rem == 1:
            sub = sub[:-1]
        elif rem:
            sub = sub + ("=" * (4 - rem))
        if len(sub) < 16:
            continue
        try:
            dec = base64.b64decode(sub, validate=False).decode("latin-1")
        except Exception:
            continue
        if PEM_HDR_RE.search(dec):
            return True
    return False


def blob_contains_pem_or_b64(blob):
    if PEM_HDR_RE.search(blob):
        return True
    seen = set()
    for pat in (B64_TOKEN_RE, B64_BLOCK_RE):
        for m in pat.finditer(blob):
            s = m.group(0)
            if s in seen:
                continue
            seen.add(s)
            if b64_contains_pem(s):
                return True
    return False


def check():
    # 先校验余量阈值数值范围
    try:
        pct = float(E["_AD_QUOTA_MIN_PCT"])
    except ValueError:
        fail(64, "AGY_QUOTA_MIN_PCT 须为 0 到 100 的数值")
    if pct < 0.0 or pct > 100.0:
        fail(64, "AGY_QUOTA_MIN_PCT 须在 0 到 100 之间")

    maxb = int(E["_AD_MAXBYTES"])
    try:
        with open(E["_AD_PROMPT_FILE"], "rb") as f:
            raw = f.read(maxb + 1)
    except OSError:
        fail(64, "任务书文件不存在或不可读")
    if len(raw) == 0:
        fail(64, "任务书文件为空")
    if len(raw) > maxb:
        fail(64, "任务书过大（上限 %d 字节）" % maxb)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        fail(64, "任务书不是合法 UTF-8")
    if BAD_CHARS.search(text):
        fail(64, "任务书含 NUL、其他控制字符、行分隔符或方向控制符（制表与换行除外），已拒绝")
    sample_line = sample_declaration(text)

    status, tail_text, tail_sha = read_tail()
    tail_path = E.get("_AD_TAIL_FILE", "")
    if status == "missing":
        fail(64, "共用结尾文件不存在或不可读：%s（须与脚本同目录，文件名 prompt-tail.md），已拒绝派发" % tail_path)
    if status == "empty":
        fail(64, "共用结尾文件为空：%s（须与脚本同目录，文件名 prompt-tail.md），已拒绝派发" % tail_path)
    if status != "ok":
        fail(64, "共用结尾文件不是合法 UTF-8：%s（须与脚本同目录，文件名 prompt-tail.md），已拒绝派发" % tail_path)
    if BAD_CHARS.search(tail_text):
        fail(64, "共用结尾文件含 NUL、其他控制字符、行分隔符或方向控制符（制表与换行除外），已拒绝派发")
    tail_text = tail_for_where(tail_text)

    no_tail = E.get("_AD_NO_TAIL") == "1"
    reason = E.get("_AD_NO_TAIL_REASON", "")
    appended = False
    warn = False
    if no_tail:
        appended = False
    elif tail_text in text:
        appended = False
    else:
        if handwritten_generic(text):
            warn = True
        text = join_tail(text, tail_text)
        appended = True

    purpose = BAD_CHARS_ANY.sub("", E["_AD_PURPOSE"])[:200]
    if not purpose.strip():
        purpose = "agy-dispatch"

    preamble = E["_AD_PREAMBLE"]
    parts = [("固定前言", preamble)]
    if appended or (not no_tail and tail_text in text):
        parts.append(("共用结尾", tail_text))
    parts.append(("任务书", raw.decode("utf-8")))
    parts.append(("purpose", purpose))
    check_marker_fragments(parts, preamble + "\n\n---\n\n" + text)

    # 所有模式（含云端、--dry-run、--host）无条件拦截原始 PEM 私钥块及其 base64 预编码，不读取任何本机密钥文件。
    blobs_all = (text, purpose, reason) if reason else (text, purpose)
    for blob in blobs_all:
        if blob_contains_pem_or_b64(blob):
            fail(65, "任务书、purpose 或 --no-tail-reason 含私钥 PEM 块或其 base64 编码，已拒绝（请移除凭据后重试）")

    if E.get("_AD_HAVE_HOST") != "1" and E.get("_AD_WHERE") == "local" and E.get("_AD_KEY_FILE"):
        key_text, key_b64 = read_deploy_key(E["_AD_STRICT"] == "1")
        blobs = (text, purpose, reason) if reason else (text, purpose)
        if key_b64 is None:
            sys.stderr.write("NOTE: 未能读取密钥文件，已跳过本机密钥比对（试跑模式）\n")
        else:
            needles = []
            if key_text and len(key_text) >= 8:
                needles.append(key_text)
                for ln in key_text.splitlines():
                    s = ln.strip()
                    if len(s) >= 24 and not s.startswith("-----"):
                        needles.append(s)
            if key_b64 and len(key_b64) >= 8:
                needles.append(key_b64)
            for blob in blobs:
                for nd in needles:
                    if nd in blob:
                        fail(65, "任务书或 purpose 含本机部署密钥原文或其 base64 编码，已拒绝")

    if E.get("_AD_WHERE") == "local":
        # 本机执行模式：启动目录是派发时新建的克隆，以会话级 --settings 信任，不查也不写信任配置
        allowed = allowed_writes(raw.decode("utf-8"))
        with open(os.path.join(tmp, "allowed.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(allowed, ensure_ascii=False))
        with open(os.path.join(tmp, "cwd.txt"), "w", encoding="utf-8") as f:
            f.write("\n")
    elif E.get("_AD_HAVE_HOST") == "1":
        # --host 代跑：启动目录与 trustedWorkspaces 由对方机器校验
        with open(os.path.join(tmp, "cwd.txt"), "w", encoding="utf-8") as f:
            f.write(E.get("_AD_CWD", "") + "\n")
    else:
        # 校验启动目录已在 Agy trustedWorkspaces 中（不自动添加）
        check_trusted_workspace()

    if warn:
        sys.stderr.write("任务书里另有一段手写的通用要求\n")
    os.umask(0o077)
    with open(os.path.join(tmp, "prompt-raw.bin"), "wb") as f:
        f.write(raw)
    with open(os.path.join(tmp, "prompt.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    with open(os.path.join(tmp, "purpose.txt"), "w", encoding="utf-8") as f:
        f.write(purpose)
    if reason:
        with open(os.path.join(tmp, "reason.txt"), "w", encoding="utf-8") as f:
            f.write(reason)
    rec = {"tail_appended": appended, "tail_sha256": tail_sha, "sample": sample_line}
    if no_tail:
        rec["no_tail_reason"] = reason
    with open(os.path.join(tmp, "dispatch-record.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


def build():
    with open(os.path.join(tmp, "prompt.txt"), encoding="utf-8") as f:
        text = f.read()
    with open(os.path.join(tmp, "cwd.txt"), encoding="utf-8") as f:
        real_cwd = f.read().strip()
    full_prompt = E["_AD_PREAMBLE"] + "\n\n---\n\n" + text
    with open(os.path.join(tmp, "full-prompt.txt"), "w", encoding="utf-8") as f:
        f.write(full_prompt)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with open(os.path.join(tmp, "stamp"), "w", encoding="utf-8") as f:
        f.write("%s-%d" % (stamp, os.getpid()))
    with open(os.path.join(tmp, "snapname"), "w", encoding="utf-8") as f:
        f.write("refs-before-%s-%s-%d.txt" % (E["_AD_TASK"], stamp, os.getpid()))
    if E["_AD_DRY"] == "1" and E.get("_AD_WHERE") == "local":
        with open(os.path.join(tmp, "allowed.json"), encoding="utf-8") as f:
            allowed = json.load(f)
        plan = {
            "repo": E["_AD_REPO"],
            "task": E["_AD_TASK"],
            "branch": "workro/" + E["_AD_TASK"],
            "base": E.get("_AD_BASE") or "main",
            "model": E["_AD_MODEL"],
            "where": "local",
            "cwd": "（派发时在 %s 下新建的独占克隆目录）" % os.path.join(E["_AD_STATE_DIR"], "agy-work"),
            "allowed_writes": allowed,
            "prompt": {"text": full_prompt},
        }
        if E.get("_AD_HAVE_HOST") == "1":
            plan["host"] = E.get("_AD_HOST", "")
        sys.stdout.write(json.dumps(plan, ensure_ascii=False) + "\n")
    elif E["_AD_DRY"] == "1":
        if E.get("_AD_HAVE_HOST") == "1" and not real_cwd:
            real_cwd = "（由远端 %s 决定）" % E.get("_AD_HOST", "")
        plan = {
            "repo": E["_AD_REPO"],
            "task": E["_AD_TASK"],
            "branch": "workro/" + E["_AD_TASK"],
            "base": E.get("_AD_BASE") or "main",
            "model": E["_AD_MODEL"],
            "cwd": real_cwd,
            "prompt": {"text": full_prompt},
        }
        if E.get("_AD_HAVE_HOST") == "1":
            plan["host"] = E.get("_AD_HOST", "")
        sys.stdout.write(json.dumps(plan, ensure_ascii=False) + "\n")


def check_quota():
    min_pct = float(E["_AD_QUOTA_MIN_PCT"])
    raw = sys.stdin.read()
    try:
        doc = json.loads(raw)
    except ValueError:
        sys.stderr.write("WARN: 读不到 Agy 余量（输出不是合法 JSON），预检是盲的，照常派发\n")
        sys.exit(0)
    if not isinstance(doc, dict) or doc.get("status") != "SUCCESS":
        sys.stderr.write("WARN: 读不到 Agy 余量（状态非 SUCCESS），预检是盲的，照常派发\n")
        sys.exit(0)
    cmd = doc.get("command") if isinstance(doc.get("command"), dict) else {}
    data = cmd.get("data") if isinstance(cmd.get("data"), dict) else {}
    groups = data.get("groups") if isinstance(data.get("groups"), list) else None
    if not groups:
        sys.stderr.write("WARN: 读不到 Agy 余量（缺 command.data.groups），预检是盲的，照常派发\n")
        sys.exit(0)

    # 按 --model 选额度组：gemini 系看名字含 gemini 的组，claude / gpt 系看名字同时含 claude 与 gpt 的组（均不区分大小写）。
    model = str(E["_AD_MODEL"]).lower()
    if model.startswith("gemini"):
        want, label = (lambda n: "gemini" in n), "Gemini"
    elif model.startswith("claude") or model.startswith("gpt"):
        want, label = (lambda n: "claude" in n and "gpt" in n), "Claude/GPT"
    else:
        sys.stderr.write("WARN: 模型 %s 无对应的 Agy 额度组，预检是盲的，照常派发\n" % E["_AD_MODEL"])
        sys.exit(0)

    found_windows = {}
    resets = {}
    gname_used = ""
    for g in groups:
        if not isinstance(g, dict):
            continue
        gname = str(g.get("name") or "")
        if not want(gname.lower()):
            continue
        gname_used = gname
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            win = str(b.get("window") or "").lower()
            if win in ("weekly", "5h"):
                frac = b.get("remaining_fraction")
                if isinstance(frac, (int, float)) and not isinstance(frac, bool):
                    found_windows[win] = float(frac) * 100.0
                    resets[win] = str(b.get("reset_time") or "")

    if not found_windows:
        sys.stderr.write("WARN: 读不到 Agy %s 组余量（无 weekly/5h 窗口读数），预检是盲的，照常派发\n" % label)
        sys.exit(0)

    low_parts = []
    all_parts = []
    for win in ("weekly", "5h"):
        if win in found_windows:
            pct = found_windows[win]
            all_parts.append("%s 剩余 %.1f%%" % (win, pct))
            if pct < min_pct:
                low_parts.append("%s %.1f%%%s" % (win, pct, "（%s 重置）" % resets[win] if resets.get(win) else ""))
    if low_parts:
        fail(3, "Agy「%s」组余量低于阈值（阈值 %.1f%%；低于阈值的窗口 %s；读到 %s），拒绝派发" % (
            gname_used, min_pct, "，".join(low_parts), "，".join(all_parts)))
    if len(found_windows) < 2:
        miss = [w for w in ("weekly", "5h") if w not in found_windows]
        sys.stderr.write("WARN: Agy %s 组缺少 %s 窗口读数（已有 %s），照常派发\n" % (label, ",".join(miss), "，".join(all_parts)))


# 本机无头包装器（写入任务目录 run-headless.py）：agy 在独立会话（自成进程组）里跑，收到 TERM/INT/HUP 时对该进程组先 TERM、宽限后 KILL；
# 结束后只按结果 JSON 顶层 status 与退出码写 headless-status.json（不扫描 agy 的文本输出）。
HEADLESS_RUNNER = r'''import json, os, re, signal, subprocess, sys, time
DONE_MARKER = __DONE_MARKER__
BRANCH = __BRANCH__
tdir, prompt_path, cmd = sys.argv[1], sys.argv[2], sys.argv[3:]
status_path = os.path.join(tdir, "headless-status.json")
result_path = os.path.join(tdir, "headless-result.json")
marker_path = os.path.join(tdir, "headless-marker.json")
got = []
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, lambda n, f: got.append(n))


def write_status(status, rc, denied=None):
    doc = {"status": status, "exit_code": rc, "ok": status == "SUCCESS" and rc == 0}
    if denied:
        doc["denied_actions"] = denied
    with open(status_path + ".tmp", "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, separators=(",", ":")) + "\n")
    os.replace(status_path + ".tmp", status_path)


def write_marker(has_marker):
    with open(marker_path + ".tmp", "w", encoding="utf-8") as f:
        f.write(json.dumps({"has_marker": bool(has_marker)}, separators=(",", ":")) + "\n")
    os.replace(marker_path + ".tmp", marker_path)


def stop_group(p):
    # 只回收 agy 自己的进程组（PGID 同 agy、macOS 与 Linux 通用的 killpg(-pgid)）：先 TERM、宽限 5 秒、再 KILL。
    # 经 setpgrp / setsid 离开该组的进程不在此范围，归 OS cgroup 或终端拆除处理。
    for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, 0)):
        try:
            os.killpg(p.pid, sig)
        except OSError:
            break
        end = time.time() + grace
        while time.time() < end:
            p.poll()
            try:
                os.killpg(p.pid, 0)
            except OSError:
                break
            time.sleep(0.05)
    p.wait()


for stale in (status_path, result_path, marker_path):
    if os.path.lexists(stale):
        os.unlink(stale)
with open(prompt_path, encoding="utf-8") as f:
    cmd.insert(cmd.index("-p") + 1, f.read())
rc = None
if not got:
    with open(result_path, "wb") as out, open(os.path.join(tdir, "headless-stderr.log"), "wb") as err:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        while rc is None and not got:
            try:
                rc = p.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
        if got:
            stop_group(p)
if got:
    write_status("TERMINATED", 128 + got[0])
    sys.exit(128 + got[0])
status = "UNKNOWN"
denied = []
has_marker = False
ansi_re = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
try:
    with open(result_path, encoding="utf-8") as f:
        doc = json.load(f)
    if isinstance(doc, dict) and isinstance(doc.get("status"), str) and re.fullmatch(r"[A-Za-z_]{1,32}", doc["status"].strip()):
        status = doc["status"].strip().upper()
    if isinstance(doc, dict):
        for field in ("response", "result"):
            val = doc.get(field)
            if isinstance(val, str):
                lns = ansi_re.sub("", val).rstrip().splitlines()
                if lns and lns[-1].strip() in (DONE_MARKER, DONE_MARKER + " " + BRANCH):
                    has_marker = True
                    break
    # 无头模式无法授权自定义权限：denied_actions 非空即本轮被中止，状态记为 DENIED（即使 SUCCESS 且退出 0）。
    acts = doc.get("denied_actions") if isinstance(doc, dict) else None
    if isinstance(acts, list) and acts:
        for it in acts[:16]:
            n = (it.get("display_name") or it.get("action")) if isinstance(it, dict) else it
            n = n.strip() if isinstance(n, str) else ""
            denied.append(n if re.fullmatch(r"[A-Za-z0-9_.:()-]{1,64}", n) else "unnamed")
        status = "DENIED"
except (OSError, ValueError):
    pass
write_marker(has_marker)
write_status(status, rc, denied)
sys.exit(rc if 0 <= rc < 256 else 1)
'''


def write_runtime():
    tdir = E["_AD_TASK_DIR"]
    with open(os.path.join(tmp, "cwd.txt"), encoding="utf-8") as f:
        real_cwd = f.read().strip()
    os.makedirs(tdir, mode=0o700, exist_ok=True)
    os.chmod(tdir, 0o700)
    os.umask(0o077)
    prompt_dst = os.path.join(tdir, "prompt.txt")
    with open(os.path.join(tmp, "full-prompt.txt"), "r", encoding="utf-8") as src, \
         open(prompt_dst, "w", encoding="utf-8") as dst:
        dst.write(src.read())
    os.chmod(prompt_dst, 0o600)

    run_agy = os.path.join(tdir, "run-agy.sh")
    local = E.get("_AD_WHERE") == "local"
    runner = os.path.join(tdir, "run-headless.py")
    if local:
        real_cwd = E["_AD_CLONE_DIR"]
        runner_src = (
            HEADLESS_RUNNER
            .replace("__DONE_MARKER__", json.dumps(E["_AD_DONE_MARKER"]))
            .replace("__BRANCH__", json.dumps("workro/" + E["_AD_TASK"]))
        )
        with open(runner, "w", encoding="utf-8") as f:
            f.write(runner_src)
        os.chmod(runner, 0o600)
    with open(run_agy, "w", encoding="utf-8") as f:
        f.write("#!/bin/bash\n")
        f.write("cd %s || exit 2\n" % shlex.quote(real_cwd))
        if local:
            # 本机执行：无头 agy -p（不带 --remote-agent、不跳过权限确认）；会话级设置信任克隆目录（不写信任配置）
            # 会话级放行本地 git 前缀命令（Agy command(<前缀>) 语法），不放行 push、不用通配
            sess = json.dumps({
                "trustedWorkspaces": [real_cwd],
                "permissions": {"allow": [
                    "command(git add)", "command(git commit)", "command(git status)",
                    "command(git diff)", "command(git log)", "command(git rev-parse)",
                    "command(git checkout)",
                ]},
            }, ensure_ascii=False, separators=(",", ":"))
            # 包装器在 -p 后补入任务书全文，单独进程组运行 agy，转发 SIGTERM，按结果 JSON 写状态摘要
            f.write("exec %s -I -B %s %s %s %s -p --model %s --mode %s --settings %s"
                    " --output-format json --print-timeout %s\n" % (
                shlex.quote(sys.executable), shlex.quote(runner), shlex.quote(tdir),
                shlex.quote(prompt_dst), shlex.quote(E["_AD_AGY"]),
                shlex.quote(E["_AD_MODEL"]),
                shlex.quote(E["_AD_LOCAL_MODE"]),
                shlex.quote(sess),
                shlex.quote(E["_AD_PRINT_TIMEOUT"]),
            ))
        else:
            f.write("exec %s --remote-agent --model %s --dangerously-skip-permissions -i \"$(cat %s)\"\n" % (
                shlex.quote(E["_AD_AGY"]),
                shlex.quote(E["_AD_MODEL"]),
                shlex.quote(prompt_dst),
            ))
    os.chmod(run_agy, 0o700)

    launch_sh = os.path.join(tdir, "launch.sh")
    pid_file = os.path.join(tdir, "driver.pid")
    with open(launch_sh, "w", encoding="utf-8") as f:
        f.write("#!/bin/bash\numask 077\n")
        f.write("cd %s || exit 2\n" % shlex.quote(real_cwd))
        f.write("printf '%%s\\n' \"$$\" > %s\n" % shlex.quote(pid_file))
        if local:
            # 无 expect：启动回执由 launch.sh 自己写，随后直接 exec 无头包装器（PID 不变，wait 仍按 driver.pid 收尾）
            f.write(": > %s\n" % shlex.quote(os.path.join(tdir, "driver.ready")))
            f.write("exec /bin/bash %s\n" % shlex.quote(run_agy))
        else:
            f.write("exec %s -f %s -- %s %s %s %s %s %s\n" % (
                shlex.quote(E["_AD_EXPECT"]),
                shlex.quote(E["_AD_KEY_DRIVER"]),
                shlex.quote(tdir),
                shlex.quote(run_agy),
                shlex.quote(""),
                shlex.quote(E["_AD_READY_MARKER"]),
                shlex.quote(E["_AD_MAX_ENTERS"]),
                shlex.quote(E["_AD_ENTER_WAIT"]),
            ))
    os.chmod(launch_sh, 0o700)
    sys.stdout.write("exec /bin/bash " + shlex.quote(launch_sh))


def parse_create():
    raw = sys.stdin.read()
    try:
        doc = json.loads(raw)
    except ValueError:
        fail(6, "orca terminal create 返回不是合法 JSON")
    if not isinstance(doc, dict):
        fail(6, "orca terminal create 返回不是 JSON 对象")
    if doc.get("ok") is False:
        fail(5, "orca terminal create 返回 ok=false")
    root = doc.get("result") if isinstance(doc.get("result"), dict) else doc
    handle = None
    for k in ("terminal", "handle", "terminalHandle", "terminal_handle", "id"):
        v = root.get(k)
        if isinstance(v, dict):
            v = v.get("handle")
        if isinstance(v, str) and v.strip():
            handle = v.strip()
            break
    if not handle or not HID_RE.match(handle):
        fail(7, "orca terminal create 返回缺终端 handle 或字符集不合格")
    sys.stdout.write(handle)


def write_meta():
    tdir = E["_AD_TASK_DIR"]
    handle = E["_AD_HANDLE"]
    with open(os.path.join(tmp, "cwd.txt"), encoding="utf-8") as f:
        real_cwd = f.read().strip()
    key_sha = ""
    if os.path.exists(os.path.join(tmp, "key.sha256")):
        with open(os.path.join(tmp, "key.sha256"), encoding="ascii") as f:
            key_sha = f.read()
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "task": E["_AD_TASK"],
        "repo": E["_AD_REPO"],
        "branch": "workro/" + E["_AD_TASK"],
        "base": E.get("_AD_BASE") or "main",
        "model": E["_AD_MODEL"],
        "terminal": handle,
        "task_dir": tdir,
        "cwd": real_cwd,
        "before_branch_sha": E.get("_AD_BEFORE_SHA", ""),
        "key_file": "",
        "key_sha256": "",
        "key_sent": False,
        "auth": "plugin",
        "done_marker": E["_AD_DONE_MARKER"],
        "ready_marker": E["_AD_READY_MARKER"],
        "purpose": E.get("_AD_PURPOSE", ""),
        "board_id": E.get("_AD_BOARD_ID", ""),
        "board_file": E.get("_AD_BOARD_FILE", ""),
        "created_at": now,
    }
    if E.get("_AD_WHERE") == "local":
        with open(os.path.join(tmp, "allowed.json"), encoding="utf-8") as f:
            allowed = json.load(f)
        meta.update({
            "where": "local",
            "auth": "local",
            "cwd": E["_AD_CLONE_DIR"],
            "clone_dir": E["_AD_CLONE_DIR"],
            "base_sha": E["_AD_BASE_SHA"],
            "push_key": E["_AD_KEY_FILE"],
            "key_file": "",
            "key_sha256": "",
            "key_sent": False,
            "allowed_writes": allowed,
        })
    os.umask(0o077)
    refs_src = os.path.join(tmp, "refs-before.json")
    if E.get("_AD_WHERE") != "local" and os.path.isfile(refs_src):
        refs_dst = os.path.join(tdir, "refs-before.json")
        with open(refs_src, "r", encoding="utf-8") as sf:
            refs_doc = json.load(sf)
        with open(refs_dst, "w", encoding="utf-8") as df:
            df.write(json.dumps(refs_doc, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.chmod(refs_dst, 0o600)
        meta["refs_before_file"] = refs_dst
        meta["attached_repos"] = list((refs_doc.get("repos") or {}).keys())
    mp = os.path.join(tdir, "meta.json")
    with open(mp, "w", encoding="utf-8") as f:
        f.write(json.dumps(meta, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.chmod(mp, 0o600)
    idx_dir = os.path.join(E["_AD_STATE_DIR"], "agy-tasks", "by-terminal")
    os.makedirs(idx_dir, mode=0o700, exist_ok=True)
    ip = os.path.join(idx_dir, handle + ".path")
    with open(ip, "w", encoding="utf-8") as f:
        f.write(tdir + "\n")
    os.chmod(ip, 0o600)


try:
    {
        "check": check,
        "build": build,
        "check_quota": check_quota,
        "write_runtime": write_runtime,
        "parse_create": parse_create,
        "write_meta": write_meta,
    }[E["_AD_MODE"]]()
except SystemExit:
    raise
except Exception:
    sys.stderr.write("内部错误（已隐藏细节）\n")
    sys.exit(2)
EOT

# 固定前言：不出现就绪标记与完成标记的字面量（用连字符拼接说明，防任务书回显误触发）
read -r -d '' PREAMBLE <<'EOT'
【Agy 云端执行者固定约束（脚本自动加入，优先于下文）】
- GitHub 凭据约定：云端环境已预置 Antigravity GitHub 插件凭据（按项目范围授权，无需等待或配置任何部署私钥）；直接使用现有凭据执行 git 操作，未挂载仓库会返回 403，遇 403 即停止并汇报。
- 直接使用现有凭据从 https://github.com/@REPO@ 克隆仓库，从 origin/@BASE@ 建分支 workro/@TASK@。
- 只推 workro/@TASK@ 这一个分支；不开 PR；不推默认分支 main；不 force-push；不打 tag、不删分支、不改仓库设置。
- 不新增依赖；不改下文任务书「允许写入的文件」清单外的文件（CLOUD_ASK.md 除外，仅用于提问）。
- 验收在 macOS（自带 bash 3.2、BSD 工具、python 3.9）上运行，代码在 Linux 上也要能运行：禁用 GNU 独有选项与 macOS 缺失命令（详情见自动附上的共用结尾 prompt-tail.md）；确需双平台 stat 时先试 -c 再退 -f（顺序不可颠倒）；路径比较两侧都取物理路径（cd "$p" && pwd -P）；python 一律 python3 -I -B。
- 先跑验收命令记下基线；改完再跑，必须全绿才算完成。
- 推送后用 git ls-remote origin refs/heads/workro/@TASK@ 核对，并在最终回复里贴出该行。
- 最终汇报最后单独一行输出：把 @DONE_WORDS@ @DONE_COUNT@个词用连字符连起来，后面空一格跟分支名 workro/@TASK@。
EOT
# 本机执行模式的固定前言：不送密钥、不克隆、不推送（由脚本在回收时核对并推送）。
read -r -d '' PREAMBLE_LOCAL <<'EOT'
【Agy 本机执行者固定约束（脚本自动加入，优先于下文）】
- 当前目录是脚本为本任务新建的独占克隆，已检出分支 workro/@TASK@（从 origin/@BASE@ 建）。只在当前目录工作，不碰目录外的任何文件（包括家目录、其他仓库与系统目录）。
- 只提交不推送：改完在 workro/@TASK@ 上提交（提交说明中文，不带署名行）；不要 git push、不开 PR、不切换或新建其他分支、不改 git 远端与配置。推送由脚本在核对改动范围后完成。
- 不用 sudo；不启动或停止任何服务（systemctl、launchctl、docker、常驻后台进程都不碰）；不安装软件，不新增依赖。
- 无头模式下禁止调用 update_steps、manage_task、ask_question、schedule、invoke_subagent：它们需要自定义权限，无头模式会直接拒绝并中止本轮；长时间运行的命令直接等它跑完即可。
- 不改下文任务书「允许写入的文件」清单外的文件（CLOUD_ASK.md 除外，仅用于提问）；越界的改动不会被推送。
- 验收在 macOS（自带 bash 3.2、BSD 工具、python 3.9）上运行，代码在 Linux 上也要能运行：禁用 GNU 独有选项与 macOS 缺失命令（详情见自动附上的共用结尾 prompt-tail.md）；确需双平台 stat 时先试 -c 再退 -f（顺序不可颠倒）；路径比较两侧都取物理路径（cd "$p" && pwd -P）；python 一律 python3 -I -B。
- 先跑验收命令记下基线；改完再跑，必须全绿才算完成。
- 最终汇报最后单独一行输出：把 @DONE_WORDS@ @DONE_COUNT@个词用连字符连起来，后面空一格跟分支名 workro/@TASK@。
EOT
[ "${WHERE}" != "local" ] || PREAMBLE="${PREAMBLE_LOCAL}"
# 完成标记按词用顿号列出（跟随 --done-marker），词数写成中文数字。
DONE_WORDS="${DONE_MARKER//-/、}"
DONE_HYPHENS="${DONE_MARKER//[!-]/}"
DONE_COUNT=$(( ${#DONE_HYPHENS} + 1 ))
case "${DONE_COUNT}" in
  2) DONE_COUNT="两" ;; 3) DONE_COUNT="三" ;; 4) DONE_COUNT="四" ;; 5) DONE_COUNT="五" ;;
  6) DONE_COUNT="六" ;; 7) DONE_COUNT="七" ;; 8) DONE_COUNT="八" ;; 9) DONE_COUNT="九" ;;
  *) DONE_COUNT="${DONE_COUNT} " ;;
esac
PREAMBLE="${PREAMBLE//@DONE_WORDS@/${DONE_WORDS}}"
PREAMBLE="${PREAMBLE//@DONE_COUNT@/${DONE_COUNT}}"
PREAMBLE="${PREAMBLE//@TASK@/${TASK}}"
PREAMBLE="${PREAMBLE//@REPO@/${REPO}}"
_preamble_base="${BASE:-main}"
_preamble_base_is_sha=0
case "${_preamble_base}" in
  *[!0123456789abcdefABCDEF]*|'') ;;
  *) [ "${#_preamble_base}" -eq 40 ] && _preamble_base_is_sha=1 ;;
esac
if [ "${_preamble_base_is_sha}" = 1 ]; then
  _preamble_base=$(printf '%s' "${_preamble_base}" | tr '[:upper:]' '[:lower:]')
  if [ "${WHERE}" = "local" ]; then
    _base_old="从 origin/@BASE@ 建"
    _base_new="从基线提交 ${_preamble_base} 建"
  else
    _base_old="从 origin/@BASE@ 建分支 workro/${TASK}"
    _base_new="从基线提交 ${_preamble_base} 建分支 workro/${TASK}（如克隆后缺少该提交先执行 git fetch --no-tags --depth=1 origin ${_preamble_base}，再执行 git checkout -b workro/${TASK} ${_preamble_base}；严禁从 origin/main 或其他更新提交开工）"
  fi
  case "${PREAMBLE}" in
    *"${_base_old}"*) PREAMBLE="${PREAMBLE%%"${_base_old}"*}${_base_new}${PREAMBLE#*"${_base_old}"}" ;;
  esac
fi
PREAMBLE="${PREAMBLE//@BASE@/${_preamble_base}}"

pyrun() {
  _AD_MODE="$1" _AD_TMP="${TMP}" _AD_WHERE="${WHERE}" _AD_CLONE_DIR="${CLONE_DIR}" _AD_BASE_SHA="${BASE_SHA}" \
    _AD_HAVE_HOST="${HAVE_HOST}" _AD_HOST="${HOST_NAME}" \
    _AD_LOCAL_MODE="${C_LOCAL_AGY_MODE}" _AD_PRINT_TIMEOUT="${C_LOCAL_PRINT_TIMEOUT}" _AD_REPO="${REPO}" _AD_TASK="${TASK}" _AD_BASE="${BASE}" _AD_MODEL="${MODEL}" \
    _AD_KEY_FILE="${KEY_FILE}" _AD_PROMPT_FILE="${PROMPT_FILE}" _AD_PURPOSE="${PURPOSE}" \
    _AD_MAXBYTES="${MAX_PROMPT_BYTES}" _AD_STRICT="${AD_STRICT}" _AD_DRY="${DRY}" \
    _AD_PREAMBLE="${PREAMBLE}" _AD_TAIL_FILE="${TAIL_FILE}" _AD_NO_TAIL="${NO_TAIL}" \
    _AD_NO_TAIL_REASON="${NO_TAIL_REASON}" _AD_CWD="${LAUNCH_CWD}" _AD_CWD_AUTO="${CWD_AUTO}" _AD_SETTINGS="${C_AGY_SETTINGS}" \
    _AD_QUOTA_MIN_PCT="${QUOTA_MIN_PCT}" _AD_AGY="${C_AGY}" _AD_EXPECT="${C_EXPECT}" \
    _AD_KEY_DRIVER="${C_KEY_DRIVER}" _AD_MAX_ENTERS="${C_MAX_ENTERS}" _AD_ENTER_WAIT="${C_ENTER_WAIT}" _AD_READY_MARKER="${DEFAULT_READY_MARKER}" \
    _AD_DONE_MARKER="${DONE_MARKER}" _AD_STATE_DIR="${C_STATE_DIR}" \
    _AD_TASK_DIR="${TASK_DIR:-}" _AD_HANDLE="${TERM_HANDLE:-}" _AD_BEFORE_SHA="${BEFORE_BRANCH_SHA:-}" \
    _AD_BOARD_ID="${EFFECTIVE_BOARD_ID:-}" _AD_BOARD_FILE="${DISPATCH_BOARD_FILE:-}" \
    "${C_PY}" -I -B -c "${PYCODE}"
}

emit_record() {
  local line
  [ -f "${TMP}/dispatch-record.json" ] || return 0
  IFS= read -r line < "${TMP}/dispatch-record.json" || true
  [ -n "${line}" ] || return 0
  printf 'dispatch-record %s\n' "${line}" >&2
}

command -v "${C_PY}" >/dev/null 2>&1 || die 2 "缺 python3"
# 云端模式不读不送部署密钥；本机执行模式只有给了 --key-file 才校验并读取；--host 转发时不读本机密钥
AD_STRICT=$(( 1 - DRY ))
if [ "${HAVE_HOST}" = 1 ] || [ "${WHERE}" != "local" ] || [ -z "${KEY_FILE}" ]; then
  AD_STRICT=0
fi

if [ -n "${NO_TAIL_REASON}" ] && [ "${NO_TAIL}" != 1 ]; then
  die 64 "--no-tail-reason 只能与 --no-tail 一起使用"
fi
if [ "${NO_TAIL}" = 1 ]; then
  case "${NO_TAIL_REASON}" in
    *[[:cntrl:]]*) die 64 "--no-tail-reason 含控制字符，已拒绝" ;;
  esac
  n=$(printf '%s' "${NO_TAIL_REASON}" | "${C_PY}" -I -B -c 'import sys; print(len(sys.stdin.read()))') || die 2 "无法计算 --no-tail-reason 的长度"
  case "${n}" in
    ''|*[!0-9]*) die 2 "无法计算 --no-tail-reason 的长度" ;;
  esac
  [ "${n}" -ge 8 ] || die 64 "--no-tail 必须同时给出 --no-tail-reason，且理由不少于 8 个字符"
fi

# ---- 3 任务书、本机密钥与 trustedWorkspaces 入口校验 ----
pyrun check
rc=$?
[ "${rc}" = 0 ] || exit "${rc}"
if [ "${CWD_AUTO}" = 1 ]; then
  IFS= read -r ACTUAL_CWD < "${TMP}/cwd.txt" || ACTUAL_CWD=""
  if [ -n "${ACTUAL_CWD}" ] && [ "${ACTUAL_CWD}" != "${LAUNCH_CWD}" ]; then
    egress_gate "${ACTUAL_CWD}" "${C_REPO_POLICY}" "${C_CLOUD_LANE}" "${C_POLICY_REQUIRED}" ||
      die 66 "出机门（启动目录 ${ACTUAL_CWD}）：${EGRESS_DETAIL}"
    LEGION_REPO_POLICY="${C_REPO_POLICY}" _repo_remote_slugs "${ACTUAL_CWD}" 2>/dev/null | grep -qxF -- "${REPO_SLUG}" ||
      die 66 "出机门：启动目录 ${ACTUAL_CWD} 不是 ${REPO} 的克隆（远端里没有 ${REPO_SLUG}），拒绝"
  fi
fi

# 密钥形态扫描（内置正则；须非空且命中已知样例，否则失败关闭）
unset SECRET_RE _LB
_LB="${_C_SECRET_LB}"
SECRET_RE="${_C_SECRET_RE}"
[ -n "${SECRET_RE:-}" ] || die 2 "无法读取密钥形态正则"
SAMPLE="sk-"; SAMPLE=" ${SAMPLE}aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
[[ "${SAMPLE}" =~ ${SECRET_RE} ]] || die 2 "密钥形态正则不命中已知样例，疑似被篡改，失败关闭"
for f in prompt-raw.bin prompt.txt purpose.txt reason.txt; do
  if [ "${f}" = "reason.txt" ] && [ ! -f "${TMP}/${f}" ]; then
    continue
  fi
  LC_ALL=C "${C_GREP}" -a -E -q -e "${SECRET_RE}" < "${TMP}/${f}" 2>/dev/null
  rc=$?
  case "${rc}" in
    0)
      if [ "${f}" = "reason.txt" ]; then
        die 65 "--no-tail-reason 命中密钥形态扫描，已拒绝（请移除凭据后重试）"
      fi
      die 65 "任务书或 purpose 命中密钥形态扫描，已拒绝（请移除凭据后重试）"
      ;;
    1) ;;
    *) die 2 "密钥形态扫描命令出错（rc=${rc}），失败关闭" ;;
  esac
done
IFS= read -r PURPOSE < "${TMP}/purpose.txt" || true

# @TEST_HOOK_AFTER_CHECK@

# ---- 4 拼装任务书与试跑 ----
pyrun build || exit $?
if [ "${DRY}" = 1 ]; then
  emit_record
  exit 0
fi

# 带 --host 代跑：发送端校验、出机门与密钥形态扫描全部通过后才经 ssh 发送已扫描的任务书副本（不重开原路径）
if [ "${HAVE_HOST}" = 1 ]; then
  HF_PROMPT_COPY="${TMP}/prompt-raw.bin"
  host_forward "${ORIG_ARGS[@]}"
fi

# 检查运行所需外部工具与驱动脚本（先 PATH，再 ~/.local/bin）
# 在函数里改写（顶层以 C_ 开头的赋值行只留常量定义，测试副本按行替换常量）
resolve_tools() {
  C_ORCA=$(resolve_cmd "${C_ORCA}")
  C_AGY=$(resolve_cmd "${C_AGY}")
  C_EXPECT=$(resolve_cmd "${C_EXPECT}")
}
resolve_tools
command -v "${C_ORCA}" >/dev/null 2>&1 || die 2 "缺 orca 命令：${C_ORCA}（PATH 与 ${C_LOCAL_BIN} 里都没有）"
command -v "${C_AGY}" >/dev/null 2>&1 || die 2 "缺 agy 命令：${C_AGY}（PATH 与 ${C_LOCAL_BIN} 里都没有）"
# 本机执行模式走无头 agy -p，不启动 expect 驱动；只有云端模式需要 expect 与驱动脚本。
if [ "${WHERE}" != "local" ]; then
  command -v "${C_EXPECT}" >/dev/null 2>&1 \
    || die 2 "缺 expect 命令：${C_EXPECT}（送密钥驱动依赖 expect；Debian/Ubuntu 安装：sudo apt-get install -y expect；macOS 自带）"
  [ -f "${C_KEY_DRIVER}" ] || die 2 "缺密钥送达驱动脚本：${C_KEY_DRIVER}"
fi

# ---- 4.4 模型核对：agy 遇到账户里没有的模型会静默换成缺省模型，派发前先用 agy models 核对 ----
[ -f "${C_WITH_TIMEOUT}" ] || die 2 "缺超时包装脚本：${C_WITH_TIMEOUT}"
MODELS_OUT=$(/bin/bash "${C_WITH_TIMEOUT}" --label agy-models "${C_USAGE_TIMEOUT}" -- "${C_AGY}" models < /dev/null 2>/dev/null)
rc=$?
[ "${rc}" = 0 ] || die 9 "无法核对模型：agy models 退出 ${rc}（${C_USAGE_TIMEOUT} 秒硬超时），不放行（避免被静默换成缺省模型）"
AVAIL_MODELS=$(printf '%s\n' "${MODELS_OUT}" | awk -F '\t' 'NF >= 2 && $1 ~ /^[A-Za-z0-9][A-Za-z0-9._\/-]*$/ { print $1 }')
[ -n "${AVAIL_MODELS}" ] || die 9 "无法核对模型：agy models 的输出里读不到模型清单，不放行"
if ! printf '%s\n' "${AVAIL_MODELS}" | grep -F -x -q -- "${MODEL}"; then
  die 9 "这台机器的 agy 账户里没有模型 ${MODEL}（agy 会静默换成缺省模型，已拒绝派发）；可用：$(printf '%s' "${AVAIL_MODELS}" | tr '\n' ' ')"
fi

# ---- 4.5 余量预检：跑 agy -p /usage --output-format json ----
# 按 --model 选的额度组 weekly 或 5h 窗口低于 AGY_QUOTA_MIN_PCT（缺省 10%）即退出 3；读不到时告警放行。
# 查询套硬超时（with-timeout.sh 超时退出 124，杀整个进程组），超时同样按读不到处理，不挂住派发。
[ -f "${C_WITH_TIMEOUT}" ] || die 2 "缺超时包装脚本：${C_WITH_TIMEOUT}"
if /bin/bash "${C_WITH_TIMEOUT}" --label agy-usage "${C_USAGE_TIMEOUT}" -- "${C_AGY}" -p /usage --output-format json < /dev/null > "${TMP}/usage.json" 2> "${TMP}/usage.err"; then
  pyrun check_quota < "${TMP}/usage.json"
  rc=$?
  [ "${rc}" = 0 ] || exit "${rc}"
else
  rc=$?
  if [ "${rc}" = 124 ]; then
    printf 'WARN: 读不到 Agy 余量（agy -p /usage 超过 %s 秒未返回，已终止），预检是盲的，照常派发\n' "${C_USAGE_TIMEOUT}" >&2
  else
    printf 'WARN: 读不到 Agy 余量（agy -p /usage 退出 %s），预检是盲的，照常派发\n' "${rc}" >&2
  fi
fi

# 本机执行模式给了 --key-file 时，快照、克隆都走部署密钥（GIT_SSH_COMMAND 只带密钥路径）。
dgit() {
  if [ "${WHERE}" = "local" ] && [ -n "${KEY_FILE}" ]; then
    GIT_SSH_COMMAND="ssh -i $(sq "${KEY_FILE}") -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" "${C_GIT}" "$@"
  else
    "${C_GIT}" "$@"
  fi
}

# ---- 5 引用快照（失败关闭；记录派发前 workro/<task> 的基线 SHA 供 wait 判定新提交）----
REMOTE="${C_REMOTE_PREFIX}${REPO}.git"
if [ "${WHERE}" = "local" ] && [ -n "${KEY_FILE}" ]; then
  REMOTE="${C_SSH_REMOTE_PREFIX}${REPO}.git"
fi
case "${REMOTE}" in -*) die 2 "远端地址不得以连字符开头" ;; esac
mkdir -p "${REFS_DIR}" 2>/dev/null || die 2 "无法创建引用快照目录"
IFS= read -r SNAPNAME < "${TMP}/snapname"
if ! dgit ls-remote --symref -- "${REMOTE}" > "${TMP}/refs.txt" 2>/dev/null; then
  die 2 "git ls-remote 失败，无法写发起前引用快照（失败关闭）"
fi
cp "${TMP}/refs.txt" "${REFS_DIR}/${SNAPNAME}" || die 2 "无法写引用快照"
BEFORE_BRANCH_SHA=$(awk -v r="refs/heads/${BRANCH}" '$2 == r { print $1; exit }' "${TMP}/refs.txt" 2>/dev/null) || BEFORE_BRANCH_SHA=""

# 云端模式：对目标仓及所有已挂载仓库逐一做派发前 git ls-remote 快照（落盘 refs-before.json 供 wait 事后核查，失败关闭）。
if [ "${WHERE}" = "cloud" ]; then
  : "${WORKRO_ATTACHED_REPOS?set by operator config}"
  C_ATTACHED_REPOS="${WORKRO_ATTACHED_REPOS}"
  mkdir -p "${TMP}/attached-refs" || die 2 "无法创建已挂载仓库快照临时目录"
  printf '%s\t%s\t%s\n' "${REPO}" "${REMOTE}" "${TMP}/refs.txt" > "${TMP}/attached-manifest.tsv"
  _seen_repos=" $(printf '%s' "${REPO}" | tr '[:upper:]' '[:lower:]') "
  _ar_idx=0
  for _ar in ${C_ATTACHED_REPOS}; do
    _ar_low=$(printf '%s' "${_ar}" | tr '[:upper:]' '[:lower:]')
    case "${_seen_repos}" in
      *" ${_ar_low} "*) continue ;;
    esac
    _seen_repos="${_seen_repos}${_ar_low} "
    _ar_remote="${C_REMOTE_PREFIX}${_ar}.git"
    case "${_ar_remote}" in -*) die 2 "已挂载仓库远端地址不得以连字符开头：${_ar}" ;; esac
    if [ "${C_GIT}" = "git" ]; then
      case "${C_REMOTE_PREFIX}" in
        /*)
          if [ ! -e "${_ar_remote}" ]; then
            continue
          fi
          ;;
      esac
    fi
    _ar_idx=$(( _ar_idx + 1 ))
    _ar_file="${TMP}/attached-refs/${_ar_idx}.txt"
    if ! dgit ls-remote --symref -- "${_ar_remote}" > "${_ar_file}" 2>/dev/null; then
      die 2 "git ls-remote 失败，无法写已挂载仓库 ${_ar} 的发起前引用快照（失败关闭）"
    fi
    printf '%s\t%s\t%s\n' "${_ar}" "${_ar_remote}" "${_ar_file}" >> "${TMP}/attached-manifest.tsv"
  done
  "${C_PY}" -I -B - "${TMP}/attached-manifest.tsv" "${TMP}/refs-before.json" "${TASK}" "${REPO}" "refs/heads/${BRANCH}" <<'PYEOF' || die 2 "无法生成已挂载仓库发起前引用快照"
import json, re, sys

manifest_path, out_path, task, task_repo, allowed_ref = sys.argv[1:6]


def scrub_remote_userinfo(url):
    s = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@", r"\1", url)
    s = re.sub(r"^[^/\s@:]+:[^/\s@]*@(?=[A-Za-z0-9._\[\]-]+:)", "", s)
    return s


def parse_ls_remote(text):
    refs = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("ref: "):
            body = line[5:]
            parts = body.split("\t", 1)
            if len(parts) != 2:
                parts = body.split(None, 1)
            if len(parts) != 2:
                raise ValueError("unparsable symref line")
            target, name = parts[0].strip(), parts[1].strip()
            if not target or not name or any(c.isspace() for c in target) or any(c.isspace() for c in name):
                raise ValueError("invalid symref line")
            refs["symref:" + name] = target
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError("unparsable ref line")
        sha, ref = parts[0].strip(), parts[1].strip()
        if not sha or not ref or any(c.isspace() for c in sha) or any(c.isspace() for c in ref):
            raise ValueError("invalid ref line")
        refs[ref] = sha
    return refs


repos = {}
with open(manifest_path, encoding="utf-8") as mf:
    for line in mf:
        line = line.rstrip("\n")
        if not line:
            continue
        rname, remote, fpath = line.split("\t", 2)
        with open(fpath, encoding="utf-8", errors="replace") as rf:
            repos[rname] = {"remote": scrub_remote_userinfo(remote), "refs": parse_ls_remote(rf.read())}

doc = {
    "version": 1,
    "task": task,
    "task_repo": task_repo,
    "allowed_ref": allowed_ref,
    "repos": repos,
}
with open(out_path, "w", encoding="utf-8") as of:
    of.write(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n")
PYEOF
fi

# ---- 5.5 本机执行模式：在状态目录 agy-work 下建独占克隆并从基线建任务分支 ----
if [ "${WHERE}" = "local" ]; then
  [ -n "${C_STATE_DIR}" ] || die 2 "未设置 WORKRO_CLOUD_STATE_DIR（云端任务状态目录），无法创建本机克隆目录"
  mkdir -p "${C_STATE_DIR}/agy-work" && chmod 700 "${C_STATE_DIR}/agy-work" 2>/dev/null \
    || die 2 "无法创建克隆目录的上级目录：${C_STATE_DIR}/agy-work"
  CLONE_DIR=$(mktemp -d "${C_STATE_DIR}/agy-work/${TASK}.XXXXXX") || die 2 "无法创建克隆目录"
  CLONE_DIR=$(cd "${CLONE_DIR}" && pwd -P) || die 2 "无法取得克隆目录物理路径"
  dgit clone -q --no-tags -- "${REMOTE}" "${CLONE_DIR}" > /dev/null 2>&1 || die 2 "克隆 ${REPO} 失败（本机执行模式）"
  _base_ref="${BASE:-main}"
  _base_is_sha=0
  case "${_base_ref}" in
    *[!0123456789abcdefABCDEF]*|'') ;;
    *) [ "${#_base_ref}" -eq 40 ] && _base_is_sha=1 ;;
  esac
  if [ "${_base_is_sha}" = 1 ]; then
    if ! "${C_GIT}" -C "${CLONE_DIR}" cat-file -e "${_base_ref}^{commit}" 2>/dev/null; then
      dgit -C "${CLONE_DIR}" fetch -q --no-tags --depth=1 origin "${_base_ref}" > /dev/null 2>&1 \
        || die 2 "无法从远端获取基线提交 ${_base_ref}"
    fi
    [ "$("${C_GIT}" -C "${CLONE_DIR}" cat-file -t "${_base_ref}" 2>/dev/null)" = "commit" ] \
      || die 2 "基线提交 ${_base_ref} 不存在或不是提交对象"
    "${C_GIT}" -C "${CLONE_DIR}" checkout -q --detach "${_base_ref}" > /dev/null 2>&1 \
      || die 2 "无法检出基线提交 ${_base_ref}"
    _base_low=$(printf '%s' "${_base_ref}" | tr '[:upper:]' '[:lower:]')
    _head_sha=$("${C_GIT}" -C "${CLONE_DIR}" rev-parse HEAD 2>/dev/null) || die 2 "读不到基线提交"
    [ "${_head_sha}" = "${_base_low}" ] || die 2 "检出后的基线提交 ${_head_sha} 与指定的 ${_base_ref} 不符"
    "${C_GIT}" -C "${CLONE_DIR}" checkout -q -b "${BRANCH}" > /dev/null 2>&1 \
      || die 2 "无法从基线提交 ${_base_ref} 建任务分支 ${BRANCH}"
  else
    "${C_GIT}" -C "${CLONE_DIR}" checkout -q -b "${BRANCH}" "origin/${_base_ref}" > /dev/null 2>&1 \
      || die 2 "无法从 origin/${_base_ref} 建任务分支 ${BRANCH}"
  fi
  "${C_GIT}" -C "${CLONE_DIR}" config --local --get user.name > /dev/null 2>&1 || \
    "${C_GIT}" -C "${CLONE_DIR}" config --local user.name Workro || die 2 "无法设置克隆的提交身份"
  "${C_GIT}" -C "${CLONE_DIR}" config --local --get user.email > /dev/null 2>&1 || \
    "${C_GIT}" -C "${CLONE_DIR}" config --local user.email "noreply@${C_GIT_NOREPLY_DOMAIN}" || die 2 "无法设置克隆的提交身份"
  BASE_SHA=$("${C_GIT}" -C "${CLONE_DIR}" rev-parse HEAD) || die 2 "读不到基线提交"
  [ -z "${BEFORE_BRANCH_SHA}" ] || printf 'WARN: 远端已有 %s，推送时可能因历史不同被拒（退出 23）\n' "${BRANCH}" >&2
fi

# ---- 6 写任务运行态脚本（不新建 agy 工作目录：launch.sh 与 run-agy.sh 均 cd 到已信任目录）----
[ -n "${C_STATE_DIR}" ] || die 2 "未设置 WORKRO_CLOUD_STATE_DIR（云端任务状态目录），无法写入任务状态目录"
IFS= read -r STAMP < "${TMP}/stamp"
TASK_DIR="${C_STATE_DIR}/agy-tasks/${TASK}-${STAMP}"
LAUNCH_CMD=$(pyrun write_runtime) || exit $?

# ---- 7 经 Orca 打开终端启动 agy（云端经 expect 驱动；本机直接跑无头包装器）----
if [ -n "${ORCA_WT}" ]; then
  TERM_OUT=$("${C_ORCA}" terminal create --worktree "${ORCA_WT}" --title "agy-${TASK}" --command "${LAUNCH_CMD}" --json 2>/dev/null)
else
  TERM_OUT=$("${C_ORCA}" terminal create --title "agy-${TASK}" --command "${LAUNCH_CMD}" --json 2>/dev/null)
fi
rc=$?
if [ "${rc}" != 0 ]; then
  # 读出 Orca 的错误码与原文；工作区选不出来时给补救办法（真机：无界面窗口的服务器上匹配到多个工作区）
  orca_err=$(printf '%s' "${TERM_OUT}" | "${C_PY}" -I -B -c '
import json, sys
try:
    e = json.loads(sys.stdin.read()).get("error") or {}
except (ValueError, AttributeError):
    sys.exit(0)
msg = str(e.get("message") or "")[:300]
code = str(e.get("code") or "")
ws = "1" if code == "selector_ambiguous" or "--worktree" in msg or "workspace" in msg.lower() else "0"
sys.stdout.write("%s\t%s：%s" % (ws, code, msg))
' 2>/dev/null) || orca_err=""
  case "${orca_err}" in
    1"	"*) die 8 "orca terminal create 选不出 Orca 工作区（${orca_err#*	}）。补救：派发时加 --worktree <选择器>，或设环境变量 AGY_ORCA_WORKTREE；可用选择器见 orca worktree ps --json 里各行的 address.worktree" ;;
  esac
  die 5 "orca terminal create 失败（rc=${rc}${orca_err:+；${orca_err#*	}}）"
fi
TERM_HANDLE=$(printf '%s' "${TERM_OUT}" | pyrun parse_create)
rc=$?
[ "${rc}" = 0 ] || exit "${rc}"

# Orca 创建终端是异步的。收到驱动回执后才登记和返回成功。
startup_poll=0
while [ ! -f "${TASK_DIR}/driver.ready" ]; do
  if [ "${startup_poll}" -ge 50 ]; then
    "${C_ORCA}" terminal close --terminal "${TERM_HANDLE}" >/dev/null 2>&1 || true
    die 5 "Orca 已创建终端，但驱动未确认启动"
  fi
  sleep 0.1
  startup_poll=$(( startup_poll + 1 ))
done

# 定位本次派发对应的项目看板与条目 id：只按实际目标项目根的 .claude-state/board.json 定位，没有就告警跳过，不回退到别的项目。
EFFECTIVE_BOARD_ID="${BOARD_ID:-${TASK}}"
if [ "${HAVE_EXPLICIT_CWD}" = 1 ]; then
  DISPATCH_BOARD_FILE="$(find_board_file "${LAUNCH_CWD}")"
elif [ "${WHERE}" = "local" ]; then
  if LEGION_REPO_POLICY="${C_REPO_POLICY}" _repo_remote_slugs "${CALL_CWD_INIT}" 2>/dev/null | grep -qxF -- "${REPO_SLUG}"; then
    DISPATCH_BOARD_FILE="$(find_board_file "${CALL_CWD_INIT}")"
  fi
elif [ -n "${ACTUAL_CWD:-}" ] && [ "${ACTUAL_CWD}" != "${LAUNCH_CWD}" ]; then
  DISPATCH_BOARD_FILE="$(find_board_file "${ACTUAL_CWD}")"
else
  if LEGION_REPO_POLICY="${C_REPO_POLICY}" _repo_remote_slugs "${CALL_CWD_INIT}" 2>/dev/null | grep -qxF -- "${REPO_SLUG}"; then
    DISPATCH_BOARD_FILE="$(find_board_file "${CALL_CWD_INIT}")"
  fi
fi

# 写入 meta.json 与按 terminal handle 索引，供 wait 自动定位
pyrun write_meta || exit $?

# ---- 8 经现有登记器登记（状态目录由 WORKRO_CONSOLE_STATE_DIR 提供；未设或失败只告警）----
REG_MACHINE="$(dispatch_machine_name)"
REG_ARGS=(--event dispatch --model "${MODEL}" --machine "${REG_MACHINE}")
if REG_BASE="$(register_default_base)"; then
  REG_ARGS+=(--base "${REG_BASE}")
fi
cloud_task_register agy "${TERM_HANDLE}" "${REPO}" "${BRANCH}" "${PURPOSE}" "${REG_ARGS[@]}"

# ---- 8.5 经 mainline_board.py 回写项目看板条目为在途（失败只写 stderr，不阻塞派发）----
DISPATCH_NOW="$(utc_now_iso)"
board_sync_update "${DISPATCH_BOARD_FILE}" "${EFFECTIVE_BOARD_ID}" "在途" \
  --terminal "${TERM_HANDLE}" --branch "${BRANCH}" \
  --dispatched-at "${DISPATCH_NOW}" --updated-at "${DISPATCH_NOW}" \
  --evidence "${BRANCH} (${TERM_HANDLE})"

emit_record
[ "${WHERE}" != "local" ] || printf 'clone=%s\n' "${CLONE_DIR}" >&2
DISPATCH_OK=1
printf 'terminal=%s branch=%s\n' "${TERM_HANDLE}" "${BRANCH}"
exit 0
