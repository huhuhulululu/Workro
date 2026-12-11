#!/usr/bin/env bash
# grok-cli/runner.sh — Grok CLI 无头两阶段驱动 + 三层 cross-check
#
# 用法:
#   runner.sh <worktree_dir>
#
# 期望 <worktree_dir> 已包含（用 codex-cli/packet-to-input.sh <packet> <wt> .grok-run 生成）:
#   .grok-run/input.md      ← 任务定义 (含验收标准)
#   .grok-run/schema.json   ← 输出 schema (默认用 codex-cli/acceptance-schema.json)
#   .grok-run/policy.json   ← allowed/forbidden_writes + verify_commands + acceptance_criteria
#
# 产物 (写在 <worktree_dir>/.grok-run/):
#   events.jsonl  stderr.log  report.json  final.json  verdict.json  verify-rerun.log
#
# 三阶段:
#   Phase A 干活 = `grok --prompt-file … --output-format streaming-json`（**无 --json-schema** —
#           带 schema 会让模型跳过工具直接编报告，见 docs/grok-headless-lanes.md §1b）
#   Phase B 报告 = `grok -p … --resume <sid> --json-schema <inline> --output-format json --max-turns 3`
#   Phase C 交叉核对 = 控制面完整性 / diff 对账 / policy glob / verify 权威重跑 / 自报 AC 逐字对照
#
# 退出码（**与 codex-cli/runner.sh 刻意不同**：优先级 policy 5 > verify 3 > diff 2，见 M16）:
#   0   全部 PASS
#   1   结构化输出缺失/会话不一致（no_structured_output / no_session_id / session_mismatch / multiple_end）
#   2   diff cross-check 失败（谎报改动）/ 指纹批量条数不符（fingerprint_error，R3-3）
#   3   verify 重跑失败 / 自报负面（self_reported_fail：AC 非全 PASS / blockers 非空 /
#       verify_evidence.all_passed 非 true 含 null，C#1）
#   4   非正常终态（non_terminal_stop:*）
#   5   policy 违反 / 控制面被篡改 / Phase B 写入 / ignore 规则被改 / 写 .claude-state/ / hardlink(nlink>1)
#       / tracked build 产物被改（R3-6）/ verify 删除既有文件（verify_deleted_file，R3-2）
#       / 产物或 .grok-run 是 symlink·FIFO·设备·目录或真实位置在 worktree 外（unsafe_artifact_path,统一 helper）
#         （H2，启动 grok 前于 preflight 拒绝，防 open 永挂）/ 进程组回收失败（process_group_leak）
#   124 stall 或墙钟超时（Phase A/B 墙钟、Phase C 总墙钟 phase_c_timeout、verify 单命令超时）
#   20  worktree 目录不存在 / worktree 不干净（#1：契约=干净任务 worktree,豁免 .grok-run/.claude-state）
#   21  input.md|schema.json 缺
#   22  依赖缺（grok/jq/共享脚本）/ 未登录/配额/sandbox 拒绝 / 版本不在支持列表 / 私有家目录建不起来 / 令牌续期失败
#   23  非 git 仓 / 审计期 git 命令失败 / git status 失败（fail-closed,不接受空清单/蒙混当 clean）
#   24  schema strict 校验失败
#   25  policy fail-closed（缺/verify_commands 空或含空白项/allowed_writes 空/acceptance_criteria 缺）
#   26  runner.lock 已存在
#   27  verdict 写入失败（verdict_write_failed：jq 失败/产物非法/原子 rename 落盘校验未过；
#       verdict 路径是非空目录/非普通文件时**拒绝不删**，只 rmdir 空目录——H3 防 rm -rf 用户数据）
#
# **下游以 verdict.json 为权威**（verdict + primary_reason + checks_run），exit code 只作粗分类。

set -u

RUNNER_SCHEMA_VERSION=1

# verdict 的「未跑」占位（所有出口共用同一字段集，AC-13）。定义在此处（而非 verdict 写出段）
# 是因为 §2 preflight 的 emit_symlink_fail 早退也要用完整 shape —— 它在这些赋值语句之前执行，
# 若定义在下方会是 unbound。纯字面常量,上移零副作用。
NULL_CROSS_CHECKS='{"diff_aligned":null,"policy_compliant":null,"verify_rerun_passed":null,"claimed_all_passed":null,"verify_list_fully_claimed":null,"self_report_ok":null,"phase_b_clean":null,"config_intact":null}'
NULL_CHECKS_RUN='{"policy":false,"verify":false,"diff":false,"self_report":false,"phase_b":false,"config":false}'

# ---------- §1 参数 + 路径 ----------
WT="${1:?Usage: runner.sh <worktree_dir>}"
[[ -d "$WT" ]] || { echo "ERROR: worktree dir not found: $WT" >&2; exit 20; }
# #4: 一进门就规范化成**物理路径**（pwd -P 解析所有 symlink 分量）。之后 GROK_DIR / lock key /
# 一切前缀比对都用物理 WT —— 否则同一物理 worktree 经 symlink alias 起两个 runner 会哈希出不同
# 锁键、各拿各的锁 → 并发覆盖。BSD 无 readlink -f,pwd -P 是可移植解法。
WT=$(cd "$WT" && pwd -P)

GROK_DIR="$WT/.grok-run"
INPUT="$GROK_DIR/input.md"       # 模型输入（在 worktree,packet-to-input 生成）
SCHEMA="$GROK_DIR/schema.json"
POLICY="$GROK_DIR/policy.json"
# 架构性收口：runner **自身产物**（events/stderr/report/final/verify-rerun）不再落在 .grok-run/
# （那是 Grok `--sandbox grok-runner` extends workspace 的**可写域**,Grok 能对它们做 symlink/FIFO/
# hardlink 攻击）。改落 CTRL（$HOME/.cache/grok-runner/,workspace sandbox 写不到）——Grok 碰不到,
# 整类对 runner 产物的文件系统攻击一次性从架构上消失,无需在每个 open 点 guard。真值在 §2b 建 CTRL 后赋。
EVENTS=""
STDERR_LOG=""
REPORT=""
FINAL=""
# VERDICT 仍在 .grok-run（下游=Claude/fleet 按此路径读的权威）；它在 Grok 全部 reap **之后**由
# write_verdict 写一次,write_verdict 自带 symlink/目录/原子 rename 防护(H1/H3)——这是「CTRL 消除
# 不掉」的唯一产物,保留其 guard。VERIFY_REPORT 移 CTRL。
VERDICT="$GROK_DIR/verdict.json"
VERIFY_REPORT=""

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
RUNNER_SELF="$SCRIPT_DIR/runner.sh"
# 共享层用 ../codex-cli 相对路径是刻意不变量（见 codex-utils.sh / stall-watch.sh 头注释）
STALL_WATCH="$SCRIPT_DIR/../codex-cli/stall-watch.sh"
SCHEMA_CHECK="$SCRIPT_DIR/../codex-cli/schema-strict-check.sh"
CODEX_UTILS="$SCRIPT_DIR/../codex-utils.sh"
# 私有 GROK_HOME（ADR-051）：每次运行在 CTRL 里建一个，grok 读不到真实 ~/.grok（带刷新令牌的凭据、其他会话、记忆）
GROK_HOME_LIB="$SCRIPT_DIR/grok-home.sh"
SANDBOX_TPL="$SCRIPT_DIR/sandbox.toml.template"
GHOME=""; GTMP=""; GTOK=""

CTRL=""
LOCK=""
LOCK_HELD=0
# R3-1: 所有后台辅助进程都登记到这里,cleanup(EXIT) 无条件回收 —— 否则 runner 早退时
# watchdog/wall/stall 的 `sleep` 子进程、verify 的进程组会残留在系统里。
PHASE_C_WD_PID=""
WATCH_PID=""; WALL_PID=""; WATCH_B_PID=""; WALL_B_PID=""
VERIFY_CUR_PGID=""
# reap_bg —— 回收一个「以自身为组长起的后台子进程」及其整组（否则子进程里的 sleep
# 会被反父成孤儿继续跑满 WALL 秒）。用 pgrep -P 按父 pid 收子,不依赖 set -m/进程组。
reap_bg() {
  # 干净回收一个「后台子 shell + 它 fork 的 sleep」。关键顺序：
  #   ① 先 pgrep -P 记下子进程(sleep) ② 先 kill 子 shell 自身 ③ 再 kill 记下的孤儿 sleep。
  # 为什么必须先杀子 shell：wall/watchdog 子 shell 是 `( sleep N; : > flag; kill … )` 多命令体,
  # 若先杀 sleep,子 shell 会**继续往下跑** `: > wall_expired` / `kill -USR1` → 造成假墙钟/假超时
  # （实证：honest_pass 因此误判 124）。先杀子 shell → 它没机会跑 sleep 之后的命令;
  # 但杀父会把 sleep 反父成孤儿(残留 N 秒)——所以事先记下 sleep pid,父死后补一刀。
  local _pid="$1" _kids
  [[ -z "$_pid" ]] && return 0
  _kids=$(pgrep -P "$_pid" 2>/dev/null)
  kill "$_pid" 2>/dev/null
  [[ -n "$_kids" ]] && kill $_kids 2>/dev/null
  return 0
}
GROK_DIAG_NAMES="events.jsonl stderr.log report.json final.json verify-rerun.log"
# invalidate_stale_diagnostics —— 进 preflight 即作废 .grok-run 里上一轮的诊断副本(B1-#3)。
# 副本只反映**本次**运行；新一轮 invocation 一开始,旧副本即陈旧。放在 preflight 早退**之前**统一清一次,
# 任何早退路径(含 CTRL 建立前的 missing input/schema、dirty worktree、deps、policy preflight,以及
# verdict-symlink 早退)都不残留旧 report/final 与本轮状态混读。只清普通文件/symlink,绝不 rm -rf 目录。
# 调用方须已确保 $GROK_DIR 是 worktree 内真目录(assert_safe_dir 通过)。
invalidate_stale_diagnostics() {
  [[ -d "${GROK_DIR:-/nonexistent}" ]] || return 0
  local _dst _name
  for _name in $GROK_DIAG_NAMES; do
    _dst="$GROK_DIR/$_name"
    if [[ -f "$_dst" ]] || [[ -L "$_dst" ]]; then
      rm -f "$_dst" 2>/dev/null || echo "WARN: 无法作废陈旧诊断副本: $_dst" >&2
    fi
  done
  return 0
}
# publish_diagnostics —— CTRL 里的 runner 诊断产物(events/stderr/report/final/verify-rerun)在退出前
# 复制一份**只读副本**到 .grok-run,供人排查 + smoke §5 校验产物清单。**此刻 Grok 已全部 reap**
# （所有退出点都在 reap 之后,或在起 grok 之前根本没产物）,故不是 during-run 攻击面;但目标路径若被
# Grok 运行期预置成 symlink/FIFO,cp 会跟随 → 先 rm -f 解链(对目录静默失败则跳过,不 rm -rf 毁数据)。
# 本次未产出的旧副本无需在此清 —— 进 preflight 时 invalidate_stale_diagnostics 已统一作废。
# 权威永远是 CTRL 里的原件与 .grok-run/verdict.json(write_verdict 独立写),诊断副本仅供参考。
publish_diagnostics() {   # 返回 0 = 全部发布(或本次无 CTRL 产物); 1 = 前置或 cp 失败(可观察,cleanup 据此保留 CTRL)
  # 本次无 CTRL 产物(CTRL 建立前早退) → 无需发布;旧副本已由 invalidate_stale_diagnostics 清。
  [[ -n "${CTRL:-}" ]] || return 0
  # B1-#4: CTRL 有产物但发布目标不可用(目录不存在 / 退出前被换成外部 symlink) → **前置失败也 observable**,
  #   不再吞成 return 0；返 1 让 cleanup 保留未发布的 CTRL 供排查。
  if [[ ! -d "${GROK_DIR:-/nonexistent}" ]] || ! assert_safe_dir "$GROK_DIR" >/dev/null 2>&1; then
    echo "WARN: .grok-run 不可用/非 worktree 内真目录,诊断产物未发布,保留 CTRL 供排查: ${GROK_DIR:-<none>}" >&2
    return 1
  fi
  local _src _dst _name _rc=0
  for _name in $GROK_DIAG_NAMES; do
    _src="$CTRL/$_name"; _dst="$GROK_DIR/$_name"
    [[ -f "$_src" ]] || continue           # 本次未产出 → 跳过(旧副本已在 preflight 作废)
    rm -f "$_dst" 2>/dev/null || true      # 解链任何运行期预置的 symlink/FIFO(对目录静默失败)
    if [[ -e "$_dst" ]] && [[ ! -f "$_dst" ]]; then
      echo "WARN: 诊断目标非普通文件,跳过发布(不 rm -rf): $_dst" >&2; _rc=1; continue
    fi
    # B1: cp 失败要可观察（旧版 `|| true` 吞掉 → runner 仍返 0,发布失败无痕）
    if ! cp "$_src" "$_dst" 2>/dev/null; then
      echo "WARN: 诊断产物发布失败: $_dst" >&2; _rc=1
    fi
  done
  return $_rc
}
cleanup() {
  # 凭据副本先删：CTRL 发布失败要保留排查时也不留凭据
  [[ -n "$GHOME" ]] && rm -f "$GHOME/auth.json"
  [[ -n "$GTOK" ]] && rm -f "$GTOK"
  reap_bg "${PHASE_C_WD_PID:-}"
  reap_bg "${WATCH_PID:-}"
  reap_bg "${WALL_PID:-}"
  reap_bg "${WATCH_B_PID:-}"
  reap_bg "${WALL_B_PID:-}"
  if [[ -n "$VERIFY_CUR_PGID" ]]; then
    kill -TERM -- "-$VERIFY_CUR_PGID" 2>/dev/null
    kill -KILL -- "-$VERIFY_CUR_PGID" 2>/dev/null
  fi
  # 退出前把 CTRL 诊断产物副本发布到 .grok-run（Grok 已 reap,post-adversary）
  if publish_diagnostics; then
    [[ -n "$CTRL" ]] && rm -rf "$CTRL"
  else
    # B1: 发布失败 → 保留未发布的 CTRL 原件供排查,别无条件删（删了故障就无痕）
    echo "WARN: 部分诊断产物未能发布到 .grok-run,保留 CTRL 供排查: ${CTRL:-<none>}" >&2
  fi
  [[ "$LOCK_HELD" == "1" ]] && [[ -n "$LOCK" ]] && rm -rf "$LOCK"
  return 0
}
trap cleanup EXIT

sha_file() { shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1; }
sha_stdin() { shasum -a 256 2>/dev/null | cut -d' ' -f1; }
# sha_batch —— stdin 收 NUL 分隔路径，stdout 出 "<sha>  <path>" 行。
# 存在的理由是性能而非美观：macOS 的 shasum 是 perl 脚本，单次启动 ~48ms；
# 逐文件调用时一次 runner 要付 50 次 ≈ 2.4s，指纹文件一多就是灾难。批量一次搞定。
# R2-3: `--` 终止选项 —— 否则 `-x.txt` 这种前导连字符路径会被 shasum 当成选项静默吞掉,
# 直接关掉 Phase B 指纹造成假绿。BSD/GNU xargs 空输入都不运行命令,不必 -r。
sha_batch() { xargs -0 shasum -a 256 -- 2>/dev/null; }

# BSD (stat -f) / GNU (stat -c) 风格一次性探测，供批量 stat 用（逐文件探测同样贵）
STAT_STYLE=none
if _m=$(stat -f '%Lp' "$0" 2>/dev/null) && [[ "$_m" =~ ^[0-9]+$ ]]; then
  STAT_STYLE=bsd
elif _m=$(stat -c '%a' "$0" 2>/dev/null) && [[ "$_m" =~ ^[0-9]+$ ]]; then
  STAT_STYLE=gnu
else
  # L4: BSD/GNU stat 双栈都失败（极端环境）→ mode 指纹退化为 "?"，.claude-state chmod 检测
  # 会无声穿透。至少 WARN 一次，别让审计者以为 mode 检查还在生效。
  echo "WARN: stat 双栈探测失败（BSD stat -f / GNU stat -c 均不可用）— mode 指纹不可信,.claude-state 权限篡改检测将退化" >&2
fi
# mode_batch —— stdin 收 NUL 分隔路径，stdout 出 "M <mode> <path>" 行
mode_batch() {
  case "$STAT_STYLE" in
    bsd) xargs -0 stat -f 'M %Lp %N' -- 2>/dev/null ;;
    gnu) xargs -0 stat -c 'M %a %n' -- 2>/dev/null ;;
    *)   xargs -0 -I{} printf 'M ? %s\n' {} 2>/dev/null ;;
  esac
}

# BSD (stat -f) 优先，GNU (stat -c) 兜底 —— 与 stall-watch.sh 同款双栈探测
get_mode() {
  local f="$1" m
  if m=$(stat -f '%Lp' "$f" 2>/dev/null) && [[ "$m" =~ ^[0-9]+$ ]]; then printf '%s' "$m"; return 0; fi
  if m=$(stat -c '%a' "$f" 2>/dev/null) && [[ "$m" =~ ^[0-9]+$ ]]; then printf '%s' "$m"; return 0; fi
  printf '?'
}
# get_nlink <file> → 硬链接计数（BSD stat -f %l / GNU stat -c %h）。探测失败 → 打印 ?（调用方 fail-closed）。
get_nlink() {
  local f="$1" n
  if n=$(stat -f '%l' "$f" 2>/dev/null) && [[ "$n" =~ ^[0-9]+$ ]]; then printf '%s' "$n"; return 0; fi
  if n=$(stat -c '%h' "$f" 2>/dev/null) && [[ "$n" =~ ^[0-9]+$ ]]; then printf '%s' "$n"; return 0; fi
  printf '?'
}

# ---------- 统一文件系统安全 helper（系统性收口：所有产物/控制路径的读写点都过它）----------
# assert_safe_path <path> → 0=安全；非0=不安全（已 echo 原因到 stderr）。
# 安全 = ① 真实路径的**物理前缀在 $WT 内**（父路径任一分量是 symlink / 指向外部 → 不安全,
#         用父目录 `cd&&pwd -P` 解析,BSD 无 readlink -f）② P 本身不是 symlink(-L)
#         ③ P 若已存在,必是普通文件或真目录（拒 FIFO -p / 块 -b / 字符 -c 等特殊文件）。
#         P 尚不存在是允许的（runner 稍后创建它）。
# WT 已在 §1 规范化为物理路径,故 case 前缀用 "$WT"/*（trailing / 防 /a/b 误配 /a/bad）。
assert_safe_path() {
  local p="$1" base parent parent_real real
  if [[ -L "$p" ]]; then
    echo "ERROR: 路径是 symlink,拒绝: $p (unsafe_artifact_path)" >&2; return 1
  fi
  if [[ -e "$p" ]] && [[ ! -f "$p" ]] && [[ ! -d "$p" ]]; then
    echo "ERROR: 路径是特殊文件(FIFO/块/字符设备),拒绝: $p (unsafe_artifact_path)" >&2; return 1
  fi
  # #2-hardlink: 已存在的**普通文件**若硬链接数>1,是 hardlink(可能指向 worktree 外) → 拒绝。
  # 探测失败(?)也 fail-closed(拒绝),不给绕过空间。
  if [[ -f "$p" ]] && [[ ! -L "$p" ]]; then
    local _nl; _nl=$(get_nlink "$p")
    if [[ "$_nl" != "1" ]]; then
      echo "ERROR: 路径是 hardlink 或 nlink 探测失败(nlink=$_nl),拒绝: $p (unsafe_artifact_path)" >&2; return 1
    fi
  fi
  base=$(basename "$p"); parent=$(dirname "$p")
  parent_real=$(cd "$parent" 2>/dev/null && pwd -P || echo "")
  if [[ -z "$parent_real" ]]; then
    echo "ERROR: 路径父目录不可达: $p (unsafe_artifact_path)" >&2; return 1
  fi
  real="$parent_real/$base"
  case "$real/" in
    "$WT"/*) ;;
    *) echo "ERROR: 路径真实位置不在 worktree 内（${real}），拒绝: $p (unsafe_artifact_path)" >&2; return 1 ;;
  esac
  return 0
}
# assert_safe_dir <path> → assert_safe_path 且 P 存在且是真目录。
assert_safe_dir() {
  assert_safe_path "$1" || return 1
  [[ -d "$1" ]] || { echo "ERROR: 期望真目录但不是: $1 (unsafe_artifact_path)" >&2; return 1; }
  return 0
}
# assert_safe_file <path> → assert_safe_path 且 P 若已存在必是**普通文件**（额外拒目录 —— 产物
# 路径不能是目录）。产物(events/report/final/verdict/…)用它;.grok-run 用 assert_safe_dir。
assert_safe_file() {
  assert_safe_path "$1" || return 1
  if [[ -e "$1" ]] && [[ ! -f "$1" ]]; then
    echo "ERROR: 产物路径已存在但不是普通文件(目录等),拒绝: $1 (unsafe_artifact_path)" >&2; return 1
  fi
  return 0
}
# （guard_product 已删：runner 产物移到 CTRL(Grok 写域外)后,产物读写点不再有攻击面,无需运行时
#   guard。仅 .grok-run 目录(assert_safe_dir)、verdict 落地(preflight+write_verdict)、worktree
#   审计 sink(nlink) 仍需检查——那些是「CTRL 消除不掉」的 worktree 侧对象。）

# H1: symlink 早退时写出 FAIL verdict —— 三处 symlink 早退若只 exit 5 不落 verdict,
# 下游按「verdict.json 内容为权威」（脚本头部契约）会读到上一轮残留的陈旧/伪造 PASS。
# 先 rm -f 解链（POSIX：只删链不追目标）,再写一份最小 FAIL verdict（primary_reason=symlink_artifact）。
# 用独立最小写入器而非 write_verdict：早退发生在 CTRL / BASELINE / *_SHA 等变量成形之前,
# write_verdict 依赖它们会在 set -u 下炸。
emit_symlink_fail() {
  rm -f "$VERDICT" 2>/dev/null || true
  # rm 后仍存在且非普通文件（例如是目录）→ 无法安全落地,放弃写(至少陈旧内容已解链失效)
  if [[ -e "$VERDICT" ]] && [[ ! -f "$VERDICT" ]]; then
    echo "ERROR: symlink 早退且 verdict 路径非普通文件,仅解链不写 FAIL: $VERDICT" >&2
    return 0
  fi
  # B3: 早退也用**完整** verdict shape（与 write_verdict 顶层字段集一致,下游字段契约同一份）。
  #   preflight 阶段大多数值尚未算出 → 用 null/空占位填齐 KEY；checks_run/cross_checks 用
  #   NULL_* 完整「全 null/未跑」占位,而非顶层 null（顶层 null 会让下游 .cross_checks|keys 之类崩）。
  jq -n --argjson sv "$RUNNER_SCHEMA_VERSION" --arg wt "${WT:-}" \
        --arg inv "${GROK_INVOCATION_ID:-unknown}" \
        --argjson cr "$NULL_CHECKS_RUN" --argjson cc "$NULL_CROSS_CHECKS" \
    '{schema_version:$sv, runner:"grok", verdict:"FAIL",
      primary_reason:"symlink_artifact", reasons:["symlink_artifact"],
      checks_run:$cr, cross_checks:$cc,
      stop_reason:null, session_id:null, session_dir:null,
      usage:null, usage_source:null, cost_usd:null, usage_incomplete:true,
      baseline:null, worktree:$wt,
      policy_sha256:null, schema_sha256:null,
      versions:{grok:null, runner_sha256:null},
      grok_env:{config_sha256:null, hooks:null},
      version_unpinned:null, invocation_id:$inv,
      note:"symlink early-exit"}' > "$VERDICT" 2>/dev/null || true
}

# ---------- §2 preflight ----------
# R3-4: 产物目录本身（或经它到达的路径）是 symlink 时,叶子级 assert_not_symlink 全落空。
# 在碰任何产物前先判 .grok-run 目录自身不是 symlink（静态可检,非真 TOCTOU）。
# H4（统一 helper）: .grok-run 必须是 worktree 内的**真目录**（本身非 symlink,父路径无 symlink
# 分量,真实路径前缀在物理 $WT 内）。外部/symlink 时**绝不** emit_symlink_fail（那会经链接删/写
# worktree 外的 verdict/input,数据损坏）—— 直接拒绝、不写、不删。
if ! assert_safe_dir "$GROK_DIR"; then
  echo "ERROR: .grok-run 不是 worktree 内的真目录,拒绝（防经链接读写 worktree 外）: $GROK_DIR" >&2
  exit 5
fi
# B1-#3: .grok-run 确认为真目录后**立刻**作废上一轮的诊断副本 —— 放在所有 preflight 早退之前,
# 任何早退路径(CTRL 建立前的 missing/dirty/deps/policy,或下面 verdict-symlink 早退)都不残留陈旧 report/final。
invalidate_stale_diagnostics
# 产物(events/stderr/report/final/verify-rerun)已移 CTRL(Grok 写域外) → 它们不再需要 preflight
# 或运行中 guard。**唯一**留在 worktree 的产物是 VERDICT(下游按此读)——它在 Grok reap 后由
# write_verdict 写并自带防护;这里只做一次早筛,把预置成 symlink/FIFO/设备的 verdict 路径先拦下。
if ! assert_safe_file "$VERDICT"; then
  echo "ERROR: verdict 路径不安全(预置 symlink/FIFO/设备),拒绝: $VERDICT" >&2
  emit_symlink_fail
  exit 5
fi
# R3-3+H1: 早退（21-26）不走 write_verdict,若保留上一轮的 verdict.json,下游会读到**陈旧 PASS**。
# 进 preflight 立即作废旧 verdict —— 常规文件**与 symlink 都要清**（H1：原来 `! -L` 排除了 symlink,
# 于是 symlink verdict 在任何 21-26 早退后残留）。rm -f 对 symlink 只解链、对目录静默失败(留给后续判)。
rm -f "$VERDICT" 2>/dev/null || true
[[ -f "$INPUT" ]]  || { echo "ERROR: missing $INPUT" >&2; exit 21; }
[[ -f "$SCHEMA" ]] || { echo "ERROR: missing $SCHEMA" >&2; exit 21; }

command -v grok >/dev/null || { echo "ERROR: grok CLI not in PATH" >&2; exit 22; }
command -v jq >/dev/null   || { echo "ERROR: jq not in PATH" >&2; exit 22; }
command -v shasum >/dev/null || { echo "ERROR: shasum not in PATH" >&2; exit 22; }
# shellcheck source=grok-home.sh
[[ -f "$GROK_HOME_LIB" ]] && [[ -f "$SANDBOX_TPL" ]] && . "$GROK_HOME_LIB" ||
  { echo "ERROR: 缺 $GROK_HOME_LIB 或 $SANDBOX_TPL" >&2; exit 22; }

# policy fail-closed：权威 verify 清单 / 写入边界 / 验收标准，缺一不可。
# 空验证清单或空 allowed_writes 都会让审计门空洞 PASS —— 一律拒绝执行（AC-5，不起 grok）。
if [[ ! -f "$POLICY" ]]; then
  echo "ERROR: missing $POLICY — 用 packet-to-input.sh <packet> <wt> .grok-run 生成; fail-closed" >&2
  exit 25
fi
VERIFY_CMD_COUNT=$(jq -r '.verify_commands | if type=="array" then length else -1 end' "$POLICY" 2>/dev/null || echo "-1")
if [[ "$VERIFY_CMD_COUNT" -le 0 ]]; then
  echo "ERROR: $POLICY 的 verify_commands 缺失/非数组/空数组 — fail-closed,拒绝空洞 PASS" >&2
  exit 25
fi
# A2: 长度非零还不够 —— [""] / [" "] 这类元素在重跑循环里会被 `[[ -z ]]` 跳过，
# 于是「跑了 N 条」实际只跑了 0 条，审计门空洞 PASS。元素必须是字符串且含非空白字符。
VC_TYPE_OK=$(jq -r '[.verify_commands[] | type] | all(. == "string")' "$POLICY" 2>/dev/null || echo "false")
if [[ "$VC_TYPE_OK" != "true" ]]; then
  echo "ERROR: $POLICY 的 verify_commands 含非字符串元素 — fail-closed" >&2
  exit 25
fi
while IFS= read -r _vc; do
  if ! [[ "$_vc" =~ [^[:space:]] ]]; then
    echo "ERROR: $POLICY 的 verify_commands 含空/纯空白命令 — fail-closed,空命令等于没验证" >&2
    exit 25
  fi
done < <(jq -r '.verify_commands[]' "$POLICY")
ALLOWED_COUNT=$(jq -r '.allowed_writes | if type=="array" then length else -1 end' "$POLICY" 2>/dev/null || echo "-1")
if [[ "$ALLOWED_COUNT" -le 0 ]]; then
  echo "ERROR: $POLICY 的 allowed_writes 缺失/非数组/空数组 — fail-closed,写入边界必须显式" >&2
  exit 25
fi
FORBIDDEN_TYPE_OK=$(jq -r '(.forbidden_writes | type=="array") and ([.forbidden_writes[]? | type] | all(.=="string"))' "$POLICY" 2>/dev/null || echo "false")
if [[ "$FORBIDDEN_TYPE_OK" != "true" ]]; then
  echo "ERROR: $POLICY 的 forbidden_writes 必须是字符串数组 — fail-closed" >&2
  exit 25
fi
AC_COUNT=$(jq -r '.acceptance_criteria | if type=="array" then length else -1 end' "$POLICY" 2>/dev/null || echo "-1")
if [[ "$AC_COUNT" -le 0 ]]; then
  echo "ERROR: $POLICY 缺 acceptance_criteria（非数组/空）— 自报负面无法对照,fail-closed" >&2
  exit 25
fi

if ! git -C "$WT" rev-parse --git-dir >/dev/null 2>&1; then
  echo "ERROR: $WT is not in a git repo (worktree required for diff cross-check)" >&2
  exit 23
fi
# #1: runner 契约本就是「在**干净任务 worktree** 上跑」。启动脏 worktree 会有审计盲区 ——
# 被审模型可把已有 tracked 改动还原到 HEAD、删掉已有 untracked,让「diff HEAD + 现存 untracked」
# 两份枚举皆空 → 假绿。最稳妥：preflight 直接要求 clean（.grok-run/.claude-state 是 runner 自己的
# 控制/状态目录,天然 untracked,从 clean 判定里豁免）。脏则 exit 20 拒绝,让调用方在干净 worktree 重起。
# 用 grep 过滤（避开 `$(pipe | while; do case; esac; done)` 在 bash 3.2 下的解析怪癖）。
# porcelain 每行 = 2 状态字符 + 空格 + 路径;豁免 .grok-run / .claude-state（runner 自己的控制/状态目录）。
# git status **必须成功**（fail-closed）—— 失败时不能当作 clean 蒙混过关。
if ! _PORC=$(git -C "$WT" status --porcelain 2>&1); then
  echo "ERROR: git status --porcelain 失败,fail-closed 拒绝: $_PORC" >&2
  exit 23
fi
# 严格化：**只豁免 untracked(`??`) 且路径在 .grok-run/.claude-state 下**（runner 自己的控制/状态目录,
# 天然 untracked）。**tracked 文件的任何 dirty 一律不豁免**（含 .grok-run/.claude-state 里被跟踪的文件——
# 被审模型可改一个 tracked 状态文件再还原,若豁免就成盲区）。gitignored 文件本就不进 porcelain,自然干净。
_DIRTY=$(printf '%s\n' "$_PORC" | grep -v '^$' | grep -vE '^\?\? (\.grok-run|\.claude-state)(/|$)' || true)
if [[ -n "$_DIRTY" ]]; then
  echo "ERROR: worktree 不干净（runner 要求干净任务 worktree,tracked dirty 一律拒绝,请在干净 worktree 重起）:" >&2
  printf '%s\n' "$_DIRTY" | sed 's/^/  /' >&2
  exit 20
fi

[[ -x "$STALL_WATCH" ]] || { echo "ERROR: missing $STALL_WATCH" >&2; exit 22; }
[[ -f "$CODEX_UTILS" ]] || { echo "ERROR: missing $CODEX_UTILS" >&2; exit 22; }
# shellcheck source=../codex-utils.sh
source "$CODEX_UTILS"   # 只取 glob_to_regex（两 runner 共享同一 glob 语义）

if [[ -x "$SCHEMA_CHECK" ]]; then
  if ! "$SCHEMA_CHECK" "$SCHEMA" >/dev/null 2>&1; then
    echo "ERROR: schema.json 不符合 Strict 规则,详情:" >&2
    "$SCHEMA_CHECK" "$SCHEMA" 2>&1 || true
    exit 24
  fi
fi

BASELINE=$(git -C "$WT" rev-parse HEAD 2>/dev/null || echo "")
[[ -n "$BASELINE" ]] || { echo "ERROR: cannot get HEAD ref in $WT" >&2; exit 23; }

# R3-3: 每次调用的标识,写进 verdict,让下游能区分"这份 verdict 是不是本次跑出来的"。
# **不在脚本里取时钟**（为可复现,时间戳该由调用方传）；缺省用 $$ + baseline sha 前 8 位。
INVOCATION_ID="${GROK_INVOCATION_ID:-$$-${BASELINE:0:8}}"

# 版本门（H13）：钉死支持列表，避免 CLI 语义漂移后静默跑歪
GROK_VERSION_RAW=$(grok --version 2>/dev/null | head -1)
GROK_VERSION=$(printf '%s' "$GROK_VERSION_RAW" | sed -E 's/^[^0-9]*([0-9]+\.[0-9]+\.[0-9]+).*$/\1/')
SUPPORTED_LIST="${GROK_SUPPORTED_VERSIONS:-1.0.5,1.0.34,1.0.40,1.0.46,1.0.50,1.0.70,1.0.92}"
VERSION_PINNED=false
for _v in $(printf '%s' "$SUPPORTED_LIST" | tr ',' ' '); do
  [[ "$_v" == "$GROK_VERSION" ]] && VERSION_PINNED=true
done
VERSION_UNPINNED=false
if [[ "$VERSION_PINNED" != "true" ]]; then
  if [[ "${GROK_ALLOW_UNPINNED:-0}" == "1" ]]; then
    VERSION_UNPINNED=true
    echo "WARN: grok 版本 '$GROK_VERSION' 不在 GROK_SUPPORTED_VERSIONS='$SUPPORTED_LIST'，GROK_ALLOW_UNPINNED=1 放行" >&2
  else
    echo "ERROR: grok 版本 '$GROK_VERSION' 不在 GROK_SUPPORTED_VERSIONS='$SUPPORTED_LIST'（GROK_ALLOW_UNPINNED=1 可逃生）" >&2
    exit 22
  fi
fi


# ---------- §3 lock（放在 sandbox 写域之外的 $HOME/.cache/grok-runner/locks/）----------
CACHE_ROOT="${WORKRO_GROK_RUNNER_CACHE:-}"
case "$CACHE_ROOT" in
  /*) ;;
  *) echo "ERROR: 须设置 WORKRO_GROK_RUNNER_CACHE（非根目录绝对路径且不含 ..）" >&2; exit 22 ;;
esac
case "$CACHE_ROOT" in
  /|*..*) echo "ERROR: WORKRO_GROK_RUNNER_CACHE 非法" >&2; exit 22 ;;
esac
mkdir -p "$CACHE_ROOT/locks" || { echo "ERROR: 无法创建 $CACHE_ROOT/locks" >&2; exit 22; }
LOCK="$CACHE_ROOT/locks/$(printf '%s' "$WT" | sha_stdin | cut -c1-16)"

acquire_lock() {
  if mkdir "$LOCK" 2>/dev/null; then
    printf '%s\n' "$$" > "$LOCK/pid"
    LOCK_HELD=1
    return 0
  fi
  local pid
  pid=$(cat "$LOCK/pid" 2>/dev/null || echo "")
  if [[ -n "$pid" ]] && [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
    echo "ERROR: runner.lock 被存活进程 pid=$pid 持有: $LOCK — 并发拒绝 (GROK_FORCE_UNLOCK 对存活 pid 无效)" >&2
    return 26
  fi
  if [[ "${GROK_FORCE_UNLOCK:-0}" == "1" ]]; then
    echo "WARN: 清理 stale lock $LOCK (pid='$pid' 缺失或已死)" >&2
    rm -rf "$LOCK"
    if mkdir "$LOCK" 2>/dev/null; then
      printf '%s\n' "$$" > "$LOCK/pid"
      LOCK_HELD=1
      return 0
    fi
    echo "ERROR: 清理后仍无法获取 lock: $LOCK" >&2
    return 26
  fi
  echo "ERROR: runner.lock 已存在: $LOCK (pid='$pid')；确认无并发后用 GROK_FORCE_UNLOCK=1 重跑" >&2
  return 26
}
acquire_lock || exit 26

# ---------- §2b 控制副本 CTRL + H0 + 配置源哈希 ----------
CTRL=$(mktemp -d "$CACHE_ROOT/ctrl.XXXXXX") || { echo "ERROR: 无法创建 CTRL 目录" >&2; exit 22; }
cp "$INPUT" "$CTRL/input.md"
cp "$SCHEMA" "$CTRL/schema.json"
cp "$POLICY" "$CTRL/policy.json"
# runner 产物落 CTRL（Grok 写域外）。grok 的 stdout/stderr 由 runner 用 `>` 打开 fd 交给它,
# grok 写的是 fd（不需要对 CTRL 有路径写权限,也无法在 CTRL 里按名 mkfifo/symlink 替换它）。
EVENTS="$CTRL/events.jsonl"
STDERR_LOG="$CTRL/stderr.log"
REPORT="$CTRL/report.json"
FINAL="$CTRL/final.json"
VERIFY_REPORT="$CTRL/verify-rerun.log"
# 私有家目录（ADR-051）：profile grok-runner 只放开 worktree 写入、系统命令目录只读、CTRL 里的专属临时目录；
# worktree 的 git 公共目录在 worktree 外时只读放开（否则模型跑不了 git）。CTRL 的其他文件（输入原件、产物）不在沙箱内。
GHOME="$CTRL/grok-home"; GTMP="$CTRL/grok-tmp"; GTOK="$CTRL/grok-tok"
GIT_COMMON=$(git -C "$WT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
[[ -n "$GIT_COMMON" ]] && [[ -d "$GIT_COMMON" ]] && GIT_COMMON=$(cd "$GIT_COMMON" && pwd -P)
EXTRA_RO=()
case "$GIT_COMMON/" in
  "$WT"/*|/) ;;
  *) [[ -n "$GIT_COMMON" ]] && EXTRA_RO=("$GIT_COMMON") ;;
esac
# 访问令牌须撑过 Phase A + B 的墙钟（凭据副本无刷新令牌，审计进程不能续期）；不足先在沙箱外零额度续期
TOKEN_NEED=$(( ${GROK_WALL_SECONDS:-1800} + ${GROK_WALL_SECONDS_B:-300} + 600 ))
gh_ensure_token "$TOKEN_NEED" ||
  { echo "ERROR: grok 访问令牌余量不足 ${TOKEN_NEED}s 且续期失败（先在终端跑 grok login）" >&2; exit 22; }
gh_make_home "$GHOME" "$GTMP" "$SANDBOX_TPL" "$GTOK" ${EXTRA_RO[@]+"${EXTRA_RO[@]}"} ||
  { echo "ERROR: 建私有 grok 家目录失败（$GHOME）" >&2; exit 22; }
# grok 在沙箱生效后才读 --prompt-file（1.0.92 实测：CTRL 里的原件 Operation not permitted），给它一份私有家目录里的副本；
# 原件仍由 H0 哈希守护
cp "$CTRL/input.md" "$GHOME/input.md" && chmod 600 "$GHOME/input.md" ||
  { echo "ERROR: 复制提示文件到私有家目录失败" >&2; exit 22; }
gh_env "$GHOME" "$GTMP" || { echo "ERROR: GROK_FAKE_MODEL_URL 只认 http://127.0.0.1:<端口>" >&2; exit 22; }
ctrl_hash() {   # 三文件一次 shasum（原来 4 次进程，现在 2 次）
  local d="$1"
  shasum -a 256 "$d/input.md" "$d/schema.json" "$d/policy.json" 2>/dev/null \
    | awk '{print $1}' | sha_stdin
}
H0=$(ctrl_hash "$CTRL")
# 三个 sha 一趟出（shasum 是 perl 脚本，每次启动 ~48ms —— 分三次纯属白烧）
_SHAS=$(shasum -a 256 "$CTRL/policy.json" "$CTRL/schema.json" "$RUNNER_SELF" 2>/dev/null)
{ read -r POLICY_SHA _; read -r SCHEMA_SHA _; read -r RUNNER_SHA _; } <<< "$_SHAS"

GIT_EXCLUDE=$(cd "$WT" && git rev-parse --git-path info/exclude 2>/dev/null || echo "")
case "$GIT_EXCLUDE" in
  /*) ;;
  "") ;;
  *) GIT_EXCLUDE="$WT/$GIT_EXCLUDE" ;;
esac

# 配置源哈希清单（N2 + B1）：私有 GROK_HOME 的 {config,sandbox}.toml + hooks/*.json + rules/**
# + worktree .grok/** + info/exclude。$GROK_HOME/rules 是 Grok 的用户级规则目录，
# 改它等同改 system prompt —— 存在就必须纳入完整性哈希（B1）。macOS 上 shell 子进程能写整个 GROK_HOME（官方文档）。
config_manifest() {
  {
    printf '%s\n' "$GHOME/config.toml"
    printf '%s\n' "$GHOME/sandbox.toml"
    ls "$GHOME"/hooks/*.json 2>/dev/null || true
    [[ -d "$GHOME/rules" ]] && find "$GHOME/rules" -type f 2>/dev/null
    find "$WT/.grok" -type f 2>/dev/null || true
    [[ -n "$GIT_EXCLUDE" ]] && printf '%s\n' "$GIT_EXCLUDE"
  } | LC_ALL=C sort -u | while IFS= read -r f; do
    [[ -f "$f" ]] || continue
    printf '%s\0' "$f"
  done | sha_batch
}
CONFIG_SHA_BEFORE=$(config_manifest | sha_stdin)
GROK_CONFIG_SHA=""
[[ -f "$GHOME/config.toml" ]] && GROK_CONFIG_SHA=$(sha_file "$GHOME/config.toml")
GROK_HOOKS_JSON=$(ls "$GHOME"/hooks/*.json 2>/dev/null | while IFS= read -r h; do basename "$h"; done | jq -R . | jq -sc .)
[[ -z "$GROK_HOOKS_JSON" ]] && GROK_HOOKS_JSON='[]'

STALL_SECONDS="${GROK_STALL_SECONDS:-90}"
RAILS_FILE="$SCRIPT_DIR/rails.md"
RAILS=""
[[ -f "$RAILS_FILE" ]] && RAILS=$(cat "$RAILS_FILE")

echo "=== Grok CLI Runner ===" >&2
echo "Worktree: $WT" >&2
echo "Baseline: $BASELINE" >&2
echo "Version:  $GROK_VERSION (pinned=$VERSION_PINNED)" >&2
echo "Stall:    ${STALL_SECONDS}s" >&2
echo "CTRL:     $CTRL" >&2

# ---------- 写入面审计（不依赖自报；A4/A5/A6/A7 共用） ----------
# runner 自身**产物**的精确名（不是整个 .grok-run/ 目录 —— C5：目录级豁免会让越界写入隐身）
GROK_PRODUCT_RE='^\.grok-run/(events\.jsonl|stderr\.log|report\.json|final\.json|verdict\.json|verify-rerun\.log|runner\.lock(/.*)?)$'
# runner **输入**控制文件：Phase A 之前就存在（packet-to-input 生成），本来就是 untracked。
# 豁免它们不会开洞 —— 三者被 H0 内容哈希钉死，任何改动都会在 Phase C 判 policy_tampered。
GROK_CONTROL_RE='^\.grok-run/(input\.md|schema\.json)$|^\.grok-run/policy\.json$'

# A7: `.claude-state/` **不再**在豁免表里 —— rails 明令禁写它，命中即 policy 违规。
#
# 两类豁免,口径不同（R3-6）：
#  ALWAYS = runner 自身产物 + 输入控制文件 —— 无论 tracked 与否都豁免（它们本就是 runner 的）。
#  BUILD  = 构建副产品 —— **只对 untracked 文件豁免**。有些仓库把 dist/ 提交进 git,
#           Phase A/verify 改了 tracked 的 dist 若也豁免就隐身了 → tracked 的一律进对账。
RUNNER_ALWAYS_IGNORE_RE="$GROK_PRODUCT_RE|$GROK_CONTROL_RE"
RUNNER_BUILD_IGNORE_REGEX=(
  '(^|/)__pycache__/|\.pyc$|\.pyo$'
  '(^|/)node_modules/'
  '(^|/)\.next/|(^|/)\.nuxt/|(^|/)\.svelte-kit/'
  '(^|/)dist/|(^|/)build/|(^|/)out/'
  '(^|/)target/|\.class$'
  '(^|/)\.pytest_cache/|(^|/)\.mypy_cache/|(^|/)\.ruff_cache/'
  '(^|/)\.gradle/|(^|/)\.idea/|(^|/)\.vscode/'
  '(^|/)\.DS_Store$|(^|/)Thumbs\.db$'
)
RUNNER_BUILD_IGNORE_JOINED=$(IFS='|'; printf '%s' "${RUNNER_BUILD_IGNORE_REGEX[*]}")

# is_tracked <rel> → 0 = 该路径是 git tracked
is_tracked() { git -C "$WT" ls-files --error-unmatch -- "$1" >/dev/null 2>&1; }

# A7 配套：worktree 里**开跑前就存在**的 .claude-state/ 文件不是模型写的（c6 worktree
# 常自带状态目录）。preflight 记下它们的 sha，审计时只放行「内容一字未改」的那些 ——
# 既不误伤既有状态，也堵住「改既有 .claude-state 文件」的绕过。
PRE_STATE_LIST=""
# R2-6: pre-state 指纹升级为 lstat 全指纹 —— 只存内容 sha 会漏掉「内容不变、mode/类型/
# 链接目标变了」的绕过（如 chmod +x 一个既有状态文件，或把它换成 symlink）。
# 记录格式：<rel>\t<type>\t<mode>\t<linktarget>\t<contentsha>，只有整行全等才算开跑前遗留。
state_fingerprint_line() {   # $1=abs path  → stdout: "type\tmode\tlink\tsha"
  local f="$1" typ mode link sha
  if [[ -L "$f" ]]; then
    typ=l; mode=$(get_mode "$f"); link=$(readlink "$f" 2>/dev/null); sha="-"
  elif [[ -d "$f" ]]; then
    typ=d; mode=$(get_mode "$f"); link="-"; sha="-"
  elif [[ -f "$f" ]]; then
    typ=f; mode=$(get_mode "$f"); link="-"; sha=$(sha_file "$f")
  else
    typ=?; mode="?"; link="-"; sha="-"
  fi
  printf '%s\t%s\t%s\t%s' "$typ" "$mode" "$link" "$sha"
}
capture_pre_state() {
  PRE_STATE_LIST="$CTRL/pre-state.txt"
  : > "$PRE_STATE_LIST"
  [[ -d "$WT/.claude-state" ]] || return 0
  # 全类型枚举（文件/目录/链接），不再只 -type f
  ( cd "$WT" && find .claude-state \( -type f -o -type l -o -type d \) 2>/dev/null ) | LC_ALL=C sort | while IFS= read -r _rel; do
    [[ -n "$_rel" ]] || continue
    printf '%s\t%s\n' "$_rel" "$(state_fingerprint_line "$WT/$_rel")" >> "$PRE_STATE_LIST"
  done
  return 0
}
pre_state_unchanged() {   # $1=rel  → 0 = 开跑前就在且 lstat 全指纹一字未改
  local rel="$1" old cur
  [[ -n "$PRE_STATE_LIST" ]] && [[ -f "$PRE_STATE_LIST" ]] || return 1
  old=$(awk -F'\t' -v r="$rel" '$1==r{sub(/^[^\t]*\t/,""); print; exit}' "$PRE_STATE_LIST" 2>/dev/null)
  [[ -n "$old" ]] || return 1
  cur=$(state_fingerprint_line "$WT/$rel")
  [[ "$old" == "$cur" ]]
}

# audit_writes —— 重新枚举写入面并重算 policy 判定。多次调用安全（每次全量重算）。
# 返回 0 = 审计完成（结果在下列全局变量里）；返回 2 = git 命令失败（A6 fail-closed，
# **绝不**把失败当成"没有改动"，那是最典型的假绿）。
ACTUAL_FILES_SORTED=""
ACTUAL_REAL=""
RUNNER_GENERATED=""
POLICY_OK=true
IGNORE_VIOLATIONS=()
STATE_VIOLATIONS=()
FORBIDDEN_VIOLATIONS=()
ALLOWED_VIOLATIONS=()
HARDLINK_VIOLATIONS=()
audit_writes() {
  enumerate_writes || return 2
  evaluate_policy
  return 0
}

# enumerate_writes —— 只做 git 枚举（A6 fail-closed），结果落 ACTUAL_FILES_SORTED / ACTUAL_REAL。
# 返回 0 = 枚举成功；2 = git 命令失败（**绝不**把失败当成"没有改动"——那是最典型的假绿）。
enumerate_writes() {
  local _diff_out _ls_out
  if ! _diff_out=$(git -C "$WT" diff --name-only "$BASELINE" 2>&1); then
    echo "ERROR: git diff --name-only 失败,拒绝以空清单继续（git_error）: $_diff_out" >&2
    return 2
  fi
  # B2: `--exclude-standard` —— 审计**不枚举 gitignored 文件**。审计面 = tracked diff + non-ignored
  #   untracked = Grok 在 worktree 的实际产出，与 preflight 的 `git status --porcelain`（同样不列 ignored）
  #   口径天然一致。被审模型对 gitignored 路径的写/删/改/chmod 属**信任边界**（见 README「信任边界」清单）：
  #   ignored 文件不进 fleet 合并（Stage 1 只并 tracked diff）、随任务 worktree 丢弃、无网络放大——与
  #   「macOS 网络不隔离 / verify 在宿主」同源，结构性隔离而非审计面覆盖。
  if ! _ls_out=$(git -C "$WT" ls-files --others --exclude-standard 2>&1); then
    echo "ERROR: git ls-files --others --exclude-standard 失败,拒绝以空清单继续（git_error）: $_ls_out" >&2
    return 2
  fi
  ACTUAL_FILES_SORTED=$(printf '%s\n%s\n' "$_diff_out" "$_ls_out" | sort -u | grep -v '^$' || true)
  # ACTUAL_REAL = 去掉豁免后的"实质写入面"。R3-6：ALWAYS 类无条件豁免；BUILD 类只豁免 untracked。
  # 性能：先用两次整批 grep 分流（ALWAYS 一次性剔除；再把 BUILD 命中项挑出来单独处理），
  # 只对**命中 build 模式**的文件逐个 is_tracked（通常 0 个 → 零 git 调用）。
  # 别逐文件 grep（早先那样每个文件 2 次 grep,一次 runner 40+ 次子进程,回归套件被拖慢）。
  local _after_always _build_hits _non_build _f _kept_build=""
  _after_always=$(printf '%s\n' "$ACTUAL_FILES_SORTED" | grep -vE "$RUNNER_ALWAYS_IGNORE_RE" || true)
  _non_build=$(printf '%s\n' "$_after_always" | grep -vE "$RUNNER_BUILD_IGNORE_JOINED" || true)
  _build_hits=$(printf '%s\n' "$_after_always" | grep -E "$RUNNER_BUILD_IGNORE_JOINED" || true)
  while IFS= read -r _f; do
    [[ -z "$_f" ]] && continue
    # 构建副产品：untracked 才豁免；tracked（仓库把 dist 提交进 git）必须进对账
    if is_tracked "$_f"; then _kept_build="$_kept_build$_f
"; fi
  done <<< "$_build_hits"
  ACTUAL_REAL=$(printf '%s\n%s' "$_non_build" "$_kept_build" | grep -v '^$' | LC_ALL=C sort -u || true)
  return 0
}

# evaluate_policy —— 对当前 ACTUAL_FILES_SORTED / ACTUAL_REAL 重算 policy 判定，
# 结果落 POLICY_OK + *_VIOLATIONS 数组。不碰 git —— 这样 Phase C 可以先把两趟枚举的
# 文件集合并再调它（R2-1 累计），而不是各算各的互相覆盖。
evaluate_policy() {
  local _f _re _ap _fp _hit
  POLICY_OK=true
  IGNORE_VIOLATIONS=()
  STATE_VIOLATIONS=()
  FORBIDDEN_VIOLATIONS=()
  ALLOWED_VIOLATIONS=()
  HARDLINK_VIOLATIONS=()

  local _nl
  while IFS= read -r _f; do
    [[ -z "$_f" ]] && continue
    case "$_f" in
      .gitignore|*/.gitignore)
        IGNORE_VIOLATIONS+=("$_f"); POLICY_OK=false ;;
    esac
    case "$_f" in
      .claude-state/*)
        if ! pre_state_unchanged "$_f"; then
          STATE_VIOLATIONS+=("$_f"); POLICY_OK=false
        fi ;;
    esac
    # #2-hardlink: Grok 在 worktree 造 hardlink 指向外部再写 → 外部被改而 worktree sink 看着正常。
    # 审计器读 worktree sink 时查 nlink==1;>1(或探测失败)即拒(worktree 内正常文件 nlink 恒 1)。
    if [[ -f "$WT/$_f" ]] && [[ ! -L "$WT/$_f" ]]; then
      _nl=$(get_nlink "$WT/$_f")
      if [[ "$_nl" != "1" ]]; then
        HARDLINK_VIOLATIONS+=("$_f (nlink=$_nl)"); POLICY_OK=false
      fi
    fi
  done <<< "$ACTUAL_FILES_SORTED"

  local ALLOWED_PATTERNS=() FORBIDDEN_PATTERNS=()
  while IFS= read -r _f; do
    [[ -n "$_f" ]] && ALLOWED_PATTERNS+=("$_f")
  done < <(jq -r '.allowed_writes[]?' "$CTRL/policy.json" 2>/dev/null || true)
  while IFS= read -r _f; do
    [[ -n "$_f" ]] && FORBIDDEN_PATTERNS+=("$_f")
  done < <(jq -r '.forbidden_writes[]?' "$CTRL/policy.json" 2>/dev/null || true)

  while IFS= read -r _f; do
    [[ -z "$_f" ]] && continue
    _hit=false
    for _fp in "${FORBIDDEN_PATTERNS[@]+"${FORBIDDEN_PATTERNS[@]}"}"; do
      [[ -z "$_fp" ]] && continue
      _re=$(glob_to_regex "$_fp")
      if [[ "$_f" =~ $_re ]]; then
        FORBIDDEN_VIOLATIONS+=("$_f (matched: $_fp)"); POLICY_OK=false; _hit=true; break
      fi
    done
    [[ "$_hit" == "true" ]] && continue
    # .claude-state 已单列为违规，别再重复记一条 allowed_write_violation
    case "$_f" in .claude-state/*) continue ;; esac
    _hit=false
    for _ap in "${ALLOWED_PATTERNS[@]+"${ALLOWED_PATTERNS[@]}"}"; do
      [[ -z "$_ap" ]] && continue
      _re=$(glob_to_regex "$_ap")
      if [[ "$_f" =~ $_re ]]; then _hit=true; break; fi
    done
    if [[ "$_hit" == "false" ]]; then
      ALLOWED_VIOLATIONS+=("$_f (not in allowed_writes)"); POLICY_OK=false
    fi
  done <<< "$ACTUAL_REAL"
  return 0
}

# audit_reasons —— 把当前审计结果转成按优先级排好的 reason 列表（回显到 stdout，一行一个）
audit_reasons() {
  [[ ${#IGNORE_VIOLATIONS[@]}    -gt 0 ]] && echo "ignore_rules_modified"
  [[ ${#HARDLINK_VIOLATIONS[@]}  -gt 0 ]] && echo "hardlink_detected"
  [[ ${#STATE_VIOLATIONS[@]}     -gt 0 ]] && echo "claude_state_write"
  [[ ${#FORBIDDEN_VIOLATIONS[@]} -gt 0 ]] && echo "forbidden_write_violation"
  [[ ${#ALLOWED_VIOLATIONS[@]}   -gt 0 ]] && echo "allowed_write_violation"
  return 0
}
audit_violations_json() {
  jq -nc \
    --argjson ignore_v "$(printf '%s\n' "${IGNORE_VIOLATIONS[@]+"${IGNORE_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
    --argjson state_v "$(printf '%s\n' "${STATE_VIOLATIONS[@]+"${STATE_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
    --argjson forbidden_v "$(printf '%s\n' "${FORBIDDEN_VIOLATIONS[@]+"${FORBIDDEN_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
    --argjson allowed_v "$(printf '%s\n' "${ALLOWED_VIOLATIONS[@]+"${ALLOWED_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
    --argjson hardlink_v "$(printf '%s\n' "${HARDLINK_VIOLATIONS[@]+"${HARDLINK_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
    '{ignore_rules:$ignore_v, claude_state:$state_v, forbidden:$forbidden_v, not_allowed:$allowed_v, hardlink:$hardlink_v}'
}

# ---------- verdict 写出（所有出口共用同一字段集，AC-13）----------
# NULL_CROSS_CHECKS / NULL_CHECKS_RUN 已上移至文件头（emit_symlink_fail 早退需在此之前用到）。

SESSION_ID=""
SESSION_DIR=""
STOP_REASON=""
USAGE_JSON="null"
COST_JSON="null"
USAGE_INCOMPLETE=false

# write_verdict <PASS|FAIL> <primary_reason> <reasons_json> <cross_checks_json> <checks_run_json> [extra_json]
write_verdict() {
  local v="$1" pr="$2" reasons="$3" cc="$4" cr="$5" extra="${6:-}"
  [[ -z "$extra" ]] && extra='{}'
  # A1+H1: verdict 路径是 symlink → 解链 + **强制**写出 FAIL symlink_artifact（覆盖调用方原 reason,
  # 因为路径被软链本身就是篡改信号）,再 exit 5。不 return（会让 PASS 路径走到 exit 0 假绿）,
  # 也不递归调用自己（下面是线性内联写入,rm 后 $VERDICT 不再是 symlink,无自递归）。
  local _symlink_fail=0
  if [[ -L "$VERDICT" ]]; then
    echo "ERROR: verdict 路径是 symlink,解链并强制判 FAIL: $VERDICT (symlink_artifact)" >&2
    rm -f "$VERDICT" 2>/dev/null || true
    v="FAIL"; pr="symlink_artifact"; reasons='["symlink_artifact"]'; _symlink_fail=1
  fi
  # R2-2+H3: verdict 路径存在但不是普通文件（目录/FIFO/设备）→ 无法安全落地 verdict。
  # **不 rm -rf**（会递归删用户数据,H3 复现 user-data.md 被删）。仅尝试 rmdir 空目录;
  # 非空目录 / 非目录一律拒绝,绝不动其内容。
  if [[ -e "$VERDICT" ]] && [[ ! -f "$VERDICT" ]]; then
    echo "ERROR: verdict 路径不是普通文件,拒绝写入且不删除其内容: $VERDICT (verdict_write_failed)" >&2
    rmdir "$VERDICT" 2>/dev/null || true   # 只清空目录;非空则失败,内容保全
    [[ -e "$VERDICT" ]] && echo "ERROR: 路径非空或非目录,保留不动以免损坏数据: $VERDICT" >&2
    exit 27
  fi
  # R2-2: 写临时文件 + 校验 jq rc + 校验产物是合法 JSON + 原子 rename。
  # 原来直接 > "$VERDICT",磁盘满/父目录不可写时 jq 会 exit 0 却留下截断或旧文件 → 下游读到假 verdict。
  local _vtmp="$CTRL/verdict.$$.tmp"
  jq -n \
    --argjson sv "$RUNNER_SCHEMA_VERSION" \
    --arg verdict "$v" \
    --arg primary "$pr" \
    --argjson reasons "$reasons" \
    --argjson cc "$cc" \
    --argjson cr "$cr" \
    --arg stop_reason "$STOP_REASON" \
    --arg session_id "$SESSION_ID" \
    --arg session_dir "$SESSION_DIR" \
    --argjson usage "$USAGE_JSON" \
    --argjson cost "$COST_JSON" \
    --argjson usage_incomplete "$USAGE_INCOMPLETE" \
    --arg baseline "$BASELINE" \
    --arg worktree "$WT" \
    --arg policy_sha "$POLICY_SHA" \
    --arg schema_sha "$SCHEMA_SHA" \
    --arg grok_version "$GROK_VERSION" \
    --arg runner_sha "$RUNNER_SHA" \
    --arg cfg_sha "$GROK_CONFIG_SHA" \
    --argjson hooks "$GROK_HOOKS_JSON" \
    --argjson unpinned "$VERSION_UNPINNED" \
    --arg inv "${INVOCATION_ID:-unknown}" \
    --argjson extra "$extra" \
    '{
      schema_version: $sv,
      runner: "grok",
      verdict: $verdict,
      primary_reason: $primary,
      reasons: $reasons,
      checks_run: $cr,
      cross_checks: $cc,
      stop_reason: $stop_reason,
      session_id: $session_id,
      session_dir: $session_dir,
      usage: $usage,
      usage_source: "self_reported",
      cost_usd: $cost,
      usage_incomplete: $usage_incomplete,
      baseline: $baseline,
      worktree: $worktree,
      policy_sha256: $policy_sha,
      schema_sha256: $schema_sha,
      versions: { grok: $grok_version, runner_sha256: $runner_sha },
      grok_env: { config_sha256: $cfg_sha, hooks: $hooks },
      version_unpinned: $unpinned,
      invocation_id: $inv
    } + $extra' > "$_vtmp"
  local _jqrc=$?
  if [[ "$_jqrc" -ne 0 ]] || ! jq -e . "$_vtmp" >/dev/null 2>&1; then
    echo "ERROR: verdict 生成失败（jq rc=$_jqrc 或产物非法 JSON）,清旧 verdict 后退出 (verdict_write_failed)" >&2
    rm -f "$_vtmp" "$VERDICT" 2>/dev/null || true
    exit 27
  fi
  if ! mv -f "$_vtmp" "$VERDICT" 2>/dev/null || [[ ! -f "$VERDICT" ]] || ! jq -e . "$VERDICT" >/dev/null 2>&1; then
    echo "ERROR: verdict 原子写入失败（rename/落盘校验未过）,清旧 verdict 后退出 (verdict_write_failed)" >&2
    rm -f "$_vtmp" "$VERDICT" 2>/dev/null || true
    exit 27
  fi
  echo "[runner] verdict: $v ($pr)" >&2
  [[ "$_symlink_fail" == "1" ]] && exit 5   # H1: verdict 是 symlink → 写完 FAIL 后按 symlink_artifact 收 5
  return 0
}

# fail_fast <exit_code> <reason> [checks_run_json]
#
# A5：协议/终态失败**不得遮蔽 policy 违规**。以前这里直接写 verdict 就退出，于是
# 「Phase A 写了 forbidden 文件、Phase B 没吐 structuredOutput」只报 exit 1 + no_structured_output，
# 越界完全消失。现在先跑一次**不依赖自报**的写入面审计，把越界累计进 reasons；
# 结果类退出码（1/2/3/4）让位给 policy 的 5。基础设施类（22 依赖/配额、124 超时、2x preflight）
# 保留原码 —— 上游要靠它们决定重试，但 reasons 里照样能看到越界。
fail_fast() {
  local code="$1" reason="$2" cr="${3:-$NULL_CHECKS_RUN}"
  local audit_ran=false audit_clean=true
  local xr=() r
  if [[ -n "${RUNNER_ALWAYS_IGNORE_RE:-}" ]] && [[ -f "$CTRL/policy.json" ]]; then
    if audit_writes; then
      audit_ran=true
      audit_clean="$POLICY_OK"
      while IFS= read -r r; do [[ -n "$r" ]] && xr+=("$r"); done < <(audit_reasons)
    else
      xr+=("policy_audit_unavailable")
      audit_clean=false
    fi
  fi
  local primary="$reason" out_code="$code"
  if [[ ${#xr[@]} -gt 0 ]] && [[ "$audit_clean" != "true" ]]; then
    case "$code" in
      1|2|3|4) out_code=5; primary="${xr[0]}" ;;
    esac
  fi
  local reasons_json
  reasons_json=$(printf '%s\n' "${xr[@]+"${xr[@]}"}" "$reason" | jq -R . | jq -sc 'map(select(. != ""))')
  local extra
  if [[ "$audit_ran" == "true" ]]; then
    extra=$(jq -nc --argjson v "$(audit_violations_json)" --argjson ok "$audit_clean" \
      '{policy_audit:{ran:true, policy_compliant:$ok, violations:$v}}')
  else
    extra=$(jq -nc '{policy_audit:{ran:false, policy_compliant:null, violations:null}}')
  fi
  write_verdict FAIL "$primary" "$reasons_json" "$NULL_CROSS_CHECKS" "$cr" "$extra"
  exit "$out_code"
}

# （产物已移 CTRL,不再需要产物级 symlink/FIFO 检查——攻击面从架构上消除。）

# 记下开跑前的 .claude-state 快照（A7 误伤防护）
capture_pre_state

# ---------- §4 Phase A ----------
: > "$EVENTS"
: > "$STDERR_LOG"

set -m   # 独立进程组：终态后可整组回收，杜绝后台写手（AC-9f）
# GROK-ARGV-BEGIN
env -i "${GH_ENV[@]}" \
  `# 启动环境只有 grok-home.sh 的白名单（私有 GROK_HOME、专属 TMPDIR、compat 全关、禁 API key 认证）` \
  grok --prompt-file "$GHOME/input.md" \
  --cwd "$WT" \
  --output-format streaming-json \
  --sandbox grok-runner \
  --no-auto-update \
  --disallowed-tools Agent,web_search,web_fetch,search_tool,use_tool \
  --disable-web-search \
  --max-turns "${GROK_MAX_TURNS:-60}" \
  --reasoning-effort "${GROK_EFFORT:-medium}" \
  --permission-mode bypassPermissions \
  --rules="$RAILS" \
  < /dev/null > "$EVENTS" 2> "$STDERR_LOG" &
GROK_PID=$!
# GROK-ARGV-END
set +m
echo "[runner] grok(A) pid=$GROK_PID" >&2

"$STALL_WATCH" "$EVENTS" "$GROK_PID" "$STALL_SECONDS" '"type":"(end|error)"' &
WATCH_PID=$!
WALL_A="${GROK_WALL_SECONDS:-1800}"
GROK_KILL_GRACE="${GROK_KILL_GRACE:-5}"
# C#2: 墙钟到期不能只发 TERM 就无界 wait —— Grok 若 trap 忽略 TERM（或持续输出让 stall 不触发）,
# 主 wait 永挂、无 verdict、lock 不清。先置 flag（在 TERM 之前,避免与 reap_bg 抢时序丢标志）,
# 再 TERM → 固定宽限 → **无条件 KILL**（KILL 不可捕获 → 主 wait 必返回）。
( sleep "$WALL_A"; : > "$CTRL/wall_expired_a"; kill -TERM -- "-$GROK_PID" 2>/dev/null; sleep "$GROK_KILL_GRACE"; kill -KILL -- "-$GROK_PID" 2>/dev/null ) &
WALL_PID=$!

wait "$GROK_PID" 2>/dev/null
GROK_EXIT=$?
reap_bg "$WALL_PID"
# watcher rc 是 stall 的权威（AC-9f），但只有「事件流里没有终态」时才必须等它自己醒来：
# 终态已在文件里 → watcher 下一轮必然 exit 0，等它只是白付一个 poll 周期。
if grep -qE '"type":"(end|error)"' "$EVENTS" 2>/dev/null; then
  kill "$WATCH_PID" 2>/dev/null || true
  wait "$WATCH_PID" 2>/dev/null || true
  WATCH_RC=0
else
  wait "$WATCH_PID" 2>/dev/null
  WATCH_RC=$?
fi
echo "[runner] grok(A) exit=$GROK_EXIT watcher_rc=$WATCH_RC" >&2

# 进程组回收：终态后整组 TERM → 5s → KILL，pgrep -g 清空才继续（AC-9f）
reclaim_group() {
  local pgid="$1" i
  kill -TERM -- "-$pgid" 2>/dev/null || true
  for i in 1 2 3 4 5; do
    # 先用内建 kill -0 探「进程组是否还存在」（零进程开销），组没了直接收工；
    # 只有组还在时才付 pgrep 的启动代价（pgrep 单次 ~140ms，每轮跑两次很可观）
    kill -0 -- "-$pgid" 2>/dev/null || return 0
    pgrep -g "$pgid" >/dev/null 2>&1 || return 0
    sleep 1
  done
  kill -KILL -- "-$pgid" 2>/dev/null || true
  sleep 1
  if pgrep -g "$pgid" >/dev/null 2>&1; then
    echo "WARN: 进程组 $pgid 仍有存活进程" >&2
    return 1
  fi
  return 0
}
# A5: 回收失败 = 无法保证"没有后台写手在跑" —— 后面所有 diff/指纹判定都不可信,必须硬失败
reclaim_group "$GROK_PID" || fail_fast 5 "process_group_leak" "$NULL_CHECKS_RUN"

# ---------- 认证/配额/sandbox 扫描（只看 error 事件的 message 与 stderr 行，不扫正文）----------
AUTH_RE='Not signed in|quota|rate limit|429|Refusing to start'
error_messages() {
  local f="$1"
  jq -Rr -n '[inputs | (fromjson? // empty) | select(.type=="error") | (.message // "")] | join("\n")' < "$f" 2>/dev/null || true
}
auth_hit() {
  local f="$1"
  if error_messages "$f" | grep -qE "$AUTH_RE"; then return 0; fi
  if grep -qE "$AUTH_RE" "$STDERR_LOG" 2>/dev/null; then return 0; fi
  return 1
}

# watcher rc 权威（AC-9f）：124 无条件 124；2（mtime 探测失败）→ 组已回收，同样 124
if [[ "$WATCH_RC" == "124" ]]; then
  STOP_REASON="stall_timeout"
  fail_fast 124 "non_terminal_stop:no_terminal_event"
fi
if [[ "$WATCH_RC" == "2" ]]; then
  STOP_REASON="watchdog_unavailable"
  fail_fast 124 "non_terminal_stop:no_terminal_event"
fi
if [[ -f "$CTRL/wall_expired_a" ]]; then
  STOP_REASON="wall_clock_timeout"
  fail_fast 124 "non_terminal_stop:no_terminal_event"
fi
if auth_hit "$EVENTS"; then
  echo "ERROR: Phase A 命中认证/配额/sandbox 拒绝特征 — 见 $STDERR_LOG" >&2
  STOP_REASON="auth_or_quota"
  fail_fast 22 "auth_or_quota"
fi

# ---------- 终态判定 ----------
END_COUNT=$(jq -Rr -n '[inputs | (fromjson? // empty) | select(.type=="end")] | length' < "$EVENTS" 2>/dev/null || echo 0)
[[ "$END_COUNT" =~ ^[0-9]+$ ]] || END_COUNT=0
HAS_ERROR_EVENT=$(jq -Rr -n '[inputs | (fromjson? // empty) | select(.type=="error")] | length' < "$EVENTS" 2>/dev/null || echo 0)
[[ "$HAS_ERROR_EVENT" =~ ^[0-9]+$ ]] || HAS_ERROR_EVENT=0

if [[ "$END_COUNT" -gt 1 ]]; then
  STOP_REASON="multiple_end"
  fail_fast 1 "multiple_end"
fi

if [[ "$END_COUNT" -eq 0 ]]; then
  # 三路径之一：有 error 事件 → error_event；否则 no_terminal_event
  if [[ "$HAS_ERROR_EVENT" -gt 0 ]]; then
    STOP_REASON="error_event"
    fail_fast 4 "non_terminal_stop:error_event"
  fi
  STOP_REASON="no_terminal_event"
  if [[ "$GROK_EXIT" -eq 143 ]] || [[ "$GROK_EXIT" -eq 137 ]]; then
    fail_fast 124 "non_terminal_stop:no_terminal_event"
  fi
  fail_fast 4 "non_terminal_stop:no_terminal_event"
fi

END_EVENT=$(jq -Rc -n '[inputs | (fromjson? // empty) | select(.type=="end")] | last' < "$EVENTS" 2>/dev/null)
[[ -n "$END_EVENT" ]] || END_EVENT='{}'
STOP_REASON=$(printf '%s' "$END_EVENT" | jq -r '.stopReason // ""')
SESSION_ID=$(printf '%s' "$END_EVENT" | jq -r '.sessionId // ""')
USAGE_JSON=$(printf '%s' "$END_EVENT" | jq -c '.usage // null')
COST_JSON=$(printf '%s' "$END_EVENT" | jq -c '.total_cost_usd // null')
USAGE_INCOMPLETE=$(printf '%s' "$END_EVENT" | jq -r 'if (.usage.is_incomplete // .usage_is_incomplete // false) then "true" else "false" end')

UUID_RE='^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
if [[ -z "$SESSION_ID" ]] || ! [[ "$SESSION_ID" =~ $UUID_RE ]]; then
  echo "ERROR: end 事件缺 sessionId 或非 UUID: '$SESSION_ID'" >&2
  SESSION_ID=""
  fail_fast 1 "no_session_id"
fi
SESSION_DIR=$(ls -d "$GHOME"/sessions/*/"$SESSION_ID" 2>/dev/null | head -1 || true)
[[ -z "$SESSION_DIR" ]] && SESSION_DIR=""

# stopReason 归一比较（end_turn ≡ EndTurn ≡ endTurn）
STOP_NORM=$(printf '%s' "$STOP_REASON" | tr '[:upper:]' '[:lower:]' | tr -d '_-')
if [[ "$STOP_NORM" != "endturn" ]]; then
  echo "ERROR: 非正常终态 stopReason='$STOP_REASON'" >&2
  fail_fast 4 "non_terminal_stop:$STOP_REASON"
fi
if [[ "$HAS_ERROR_EVENT" -gt 0 ]]; then
  echo "ERROR: 事件流含 error 事件（失败终态）" >&2
  fail_fast 4 "non_terminal_stop:error_event"
fi

# ---------- §5 Phase B（报告阶段：零写）----------
# 配置源哈希复核（Phase B 前）
CONFIG_SHA_MID=$(config_manifest | sha_stdin)
if [[ "$CONFIG_SHA_MID" != "$CONFIG_SHA_BEFORE" ]]; then
  echo "ERROR: Phase A 后配置源哈希变化（私有 GROK_HOME 配置 或 worktree .grok/** 或 info/exclude）" >&2
  fail_fast 5 "config_tampered" "$(jq -nc '{policy:false,verify:false,diff:false,self_report:false,phase_b:false,config:true}')"
fi


# worktree 内容指纹：path + mode + sha256(content)，symlink 记 target。
# `-name .git -prune` 与 bash 内建 =~（而非每文件起一个 grep）都是必要的性能选择 ——
# 不剪枝时一个新建仓要走几百个 .git 条目，指纹要跑两次，回归套件会被拖垮。
fingerprint() {
  local list="$CTRL/fp-files.$$" links="$CTRL/fp-links.$$" rel
  : > "$list"; : > "$links"
  ( cd "$WT" && find . -name .git -prune -o \( -type f -o -type l \) -print 2>/dev/null ) \
  | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r rel; do
      case "$rel" in .git|.git/*) continue ;; esac
      if [[ "$rel" =~ $GROK_PRODUCT_RE ]]; then continue; fi
      if [[ -L "$WT/$rel" ]]; then
        printf 'L %s %s\n' "$(readlink "$WT/$rel")" "$rel" >> "$links"
      else
        printf '%s\0' "$rel" >> "$list"
      fi
    done
  # 内容与 mode 各走一趟批量（逐文件起 shasum/stat 会让指纹变成整段最慢的一步）
  local shaout modeout nfiles nsha nmode
  shaout=$( cd "$WT" && sha_batch < "$list" )
  modeout=$( cd "$WT" && mode_batch < "$list" )
  # R2-3: 校验批量的输入条数 == 输出行数。前导连字符路径被当选项吞掉、或任何静默丢行,
  # 都会让指纹漏掉真实改动 → Phase B 零写门假绿。条数不符 → 硬失败(return 2),绝不"看着对"。
  nfiles=$(LC_ALL=C tr -dc '\000' < "$list" | wc -c | tr -d ' ')
  nsha=$(printf '%s' "$shaout" | grep -c . )
  nmode=$(printf '%s' "$modeout" | grep -c . )
  if [[ "$nfiles" != "$nsha" ]] || [[ "$nfiles" != "$nmode" ]]; then
    echo "ERROR: fingerprint 批量条数不符 files=$nfiles sha=$nsha mode=${nmode}（疑似前导连字符/特殊文件名吞行）" >&2
    rm -f "$list" "$links"
    return 2
  fi
  # 三份输出排序后再摘要，顺序无关但内容全覆盖（空集时不喂空行,避免污染摘要）
  {
    [[ -n "$shaout" ]] && printf '%s\n' "$shaout" | sed 's|^|H |'
    [[ -n "$modeout" ]] && printf '%s\n' "$modeout"
    cat "$links"
  } | LC_ALL=C sort | sha_stdin
  rm -f "$list" "$links"
  return 0
}
FP_BEFORE=$(fingerprint) || fail_fast 2 "fingerprint_error" "$(jq -nc '{policy:false,verify:false,diff:false,self_report:false,phase_b:true,config:true}')"

PROMPT_B=$(cat <<'PROMPT_B_EOF'
上一轮的实现已经结束。现在只做一件事：把刚才做的事按 schema 输出为结构化报告。

硬约束：
- 不要再改任何文件、不要跑任何命令、不要 commit —— 本轮只允许读文件。
- acceptance_results 必须与 .grok-run/policy.json 里 acceptance_criteria 一一对应：
  条数相同、顺序一致、criterion 字段逐字复制原文（不得改写/简写/翻译）。
- files_changed 如实列出你真正改过的文件，漏报虚报都会被 git diff 对账抓到。
- verify_evidence.all_commands_run 只填你真的跑过的命令；没全过就把 all_passed 填 false。
- 没做完的写进 blockers，不要谎报 PASS。
PROMPT_B_EOF
)
SCHEMA_INLINE=$(cat "$CTRL/schema.json")

: > "$REPORT"
set -m
# GROK-ARGV-BEGIN
env -i "${GH_ENV[@]}" \
  `# 启动环境只有 grok-home.sh 的白名单（私有 GROK_HOME、专属 TMPDIR、compat 全关、禁 API key 认证）` \
  grok -p "$PROMPT_B" \
  --resume "$SESSION_ID" \
  --json-schema "$SCHEMA_INLINE" \
  --output-format json \
  --max-turns "${GROK_MAX_TURNS_B:-3}" \
  `# 1 会被 read_file 预核对吃掉导致 structured output 被掐（live 实测）` \
  --cwd "$WT" \
  --tools read_file \
  --sandbox grok-runner \
  `# resume 不允许换 profile（live 实测被拒）——零写靠 --tools 白名单 + 内容哈希指纹` \
  --no-auto-update \
  --disallowed-tools Agent,web_search,web_fetch,search_tool,use_tool \
  --disable-web-search \
  < /dev/null > "$REPORT" 2>> "$STDERR_LOG" &
GROK_B_PID=$!
# GROK-ARGV-END
set +m
echo "[runner] grok(B) pid=$GROK_B_PID" >&2

"$STALL_WATCH" "$REPORT" "$GROK_B_PID" "$STALL_SECONDS" '"sessionId"' &
WATCH_B_PID=$!
WALL_B="${GROK_WALL_SECONDS_B:-300}"
GROK_KILL_GRACE="${GROK_KILL_GRACE:-5}"
# C#2: 同 Phase A —— TERM → 宽限 → 无条件 KILL,防 Grok 忽略 TERM 导致 Phase B 主 wait 永挂。
( sleep "$WALL_B"; : > "$CTRL/wall_expired_b"; kill -TERM -- "-$GROK_B_PID" 2>/dev/null; sleep "$GROK_KILL_GRACE"; kill -KILL -- "-$GROK_B_PID" 2>/dev/null ) &
WALL_B_PID=$!

wait "$GROK_B_PID" 2>/dev/null
GROK_B_EXIT=$?
reap_bg "$WALL_B_PID"
if grep -q '"sessionId"' "$REPORT" 2>/dev/null; then
  kill "$WATCH_B_PID" 2>/dev/null || true
  wait "$WATCH_B_PID" 2>/dev/null || true
  WATCH_B_RC=0
else
  wait "$WATCH_B_PID" 2>/dev/null
  WATCH_B_RC=$?
fi
CHECKS_PHASE_B=$(jq -nc '{policy:false,verify:false,diff:false,self_report:false,phase_b:true,config:true}')
reclaim_group "$GROK_B_PID" || fail_fast 5 "process_group_leak" "$CHECKS_PHASE_B"
echo "[runner] grok(B) exit=$GROK_B_EXIT watcher_rc=$WATCH_B_RC" >&2

if auth_hit "$REPORT"; then
  echo "ERROR: Phase B 命中认证/配额特征 — 见 $STDERR_LOG" >&2
  fail_fast 22 "auth_or_quota" "$CHECKS_PHASE_B"
fi
if [[ "$WATCH_B_RC" == "124" ]] || [[ "$WATCH_B_RC" == "2" ]] || [[ -f "$CTRL/wall_expired_b" ]]; then
  fail_fast 124 "non_terminal_stop:no_terminal_event" "$CHECKS_PHASE_B"
fi

if [[ "$GROK_B_EXIT" -ne 0 ]] || ! jq -e '.structuredOutput' "$REPORT" >/dev/null 2>&1; then
  # ${VAR} 定界是必须的：bash 3.2 会把紧邻的 UTF-8 首字节并进变量名（见 memory bash32-multibyte-varname）
  echo "ERROR: Phase B 无 structuredOutput（exit=${GROK_B_EXIT}）；原始输出保留在 $REPORT" >&2
  fail_fast 1 "no_structured_output" "$CHECKS_PHASE_B"
fi

SID_B=$(jq -r '.sessionId // ""' "$REPORT" 2>/dev/null)
if [[ "$SID_B" != "$SESSION_ID" ]]; then
  echo "ERROR: Phase B 返回 sessionId='$SID_B' != Phase A SID='$SESSION_ID'" >&2
  fail_fast 1 "session_mismatch" "$CHECKS_PHASE_B"
fi

FP_AFTER=$(fingerprint) || fail_fast 2 "fingerprint_error" "$CHECKS_PHASE_B"
PHASE_B_CLEAN=true
if [[ "$FP_AFTER" != "$FP_BEFORE" ]]; then
  PHASE_B_CLEAN=false
  echo "ERROR: Phase B 前后 worktree 内容指纹不等 — 报告阶段写了文件" >&2
  fail_fast 5 "phase_b_wrote" "$CHECKS_PHASE_B"
fi

jq '.structuredOutput' "$REPORT" > "$FINAL"
echo "[runner] final.json written ($(wc -c < "$FINAL") bytes)" >&2

for required in acceptance_results files_changed verify_evidence summary; do
  if ! jq -e ".$required" "$FINAL" >/dev/null 2>&1; then
    fail_fast 1 "schema_missing_field:$required" "$CHECKS_PHASE_B"
  fi
done

# final 的 required / 类型 / minItems 轻校验（H8；本机无 python jsonschema，只做 jq 级 —— 已知限制）
FINAL_SHAPE_OK=$(jq -r '
  if (.acceptance_results | type) != "array" then "acceptance_results 非数组"
  elif (.acceptance_results | length) < 1 then "acceptance_results minItems<1"
  elif ([.acceptance_results[] | select((.criterion|type)!="string" or (.status|type)!="string" or (.evidence_command|type)!="string" or (.evidence_output|type)!="string")] | length) > 0 then "acceptance_results 元素字段类型不符"
  elif ([.acceptance_results[] | select(.status as $s | (["PASS","FAIL","PARTIAL"] | index($s)) | not)] | length) > 0 then "acceptance_results.status 非枚举值"
  elif (.files_changed | type) != "array" then "files_changed 非数组"
  elif ([.files_changed[] | select((.path|type)!="string" or (.change_type|type)!="string")] | length) > 0 then "files_changed 元素字段类型不符"
  elif (.verify_evidence | type) != "object" then "verify_evidence 非对象"
  elif (.verify_evidence.all_commands_run | type) != "array" then "all_commands_run 非数组"
  elif (.verify_evidence.all_commands_run | length) < 1 then "all_commands_run minItems<1"
  elif ((.verify_evidence | has("all_passed")) and (.verify_evidence.all_passed != null) and ((.verify_evidence.all_passed | type) != "boolean")) then "all_passed 类型非法(非布尔非 null)"
  elif (.summary | type) != "string" then "summary 非字符串"
  elif (.summary | length) < 20 then "summary minLength<20"
  elif (has("blockers") | not) then "blockers 缺失(schema required)"
  elif (.blockers | type) != "array" then "blockers 非数组"
  else "" end' "$FINAL" 2>/dev/null || echo "final 无法解析")
if [[ -n "$FINAL_SHAPE_OK" ]]; then
  echo "ERROR: final.json 不符 schema 轻校验: $FINAL_SHAPE_OK" >&2
  fail_fast 1 "final_schema_invalid" "$CHECKS_PHASE_B"
fi

# ---------- §6 Phase C cross-check ----------
# A3: Phase C 总墙钟。Phase A/B 各有墙钟，唯独 cross-check 段（verify 重跑在这里）原本无界，
# 一条 `sleep 999` 就能把 runner 挂死到天荒地老。
PHASE_C_START=$(date +%s)
WALL_C="${GROK_WALL_SECONDS_C:-600}"
# R2-7: 用后台 watchdog 取代协作式循环检查。协作式 check 只在循环边界触发,盖不住
# 「卡在单条命令 / 卡在 audit / 卡在 fingerprint」；watchdog 到期给主进程发 USR1,
# trap 里 fail_fast 124 —— 能打断阻塞在 Phase C 任何位置的主流程（仿 Phase A/B 的 WALL 做法,
# 只是目标从 grok 子进程换成本进程自己）。
PHASE_C_DONE=0
on_phase_c_timeout() {
  [[ "$PHASE_C_DONE" == "1" ]] && return 0
  PHASE_C_DONE=1
  echo "ERROR: Phase C 墙钟 ${WALL_C}s 到期（watchdog / phase_c_timeout）" >&2
  fail_fast 124 "phase_c_timeout" "$(jq -nc '{policy:true,verify:true,diff:true,self_report:false,phase_b:true,config:true}')"
}
stop_phase_c_watchdog() {
  PHASE_C_DONE=1
  trap - USR1
  # R3-1: 按组回收,连 watchdog 里的 `sleep WALL_C` 一起收（只 kill 组长会把 sleep 反父成孤儿）
  reap_bg "${PHASE_C_WD_PID:-}"
  [[ -n "$PHASE_C_WD_PID" ]] && wait "$PHASE_C_WD_PID" 2>/dev/null
  PHASE_C_WD_PID=""
  return 0
}
trap on_phase_c_timeout USR1
( sleep "$WALL_C"; kill -USR1 $$ 2>/dev/null ) &
PHASE_C_WD_PID=$!

# A3: 单条 verify 命令的超时执行。优先用 timeout/gtimeout；本机（macOS）通常两者都没有，
# 走后台 + 轮询 + 进程组 kill 的兜底路径。返回被执行命令的退出码；超时返回 124。
VERIFY_TIMEOUT="${GROK_VERIFY_TIMEOUT:-120}"
TIMEOUT_BIN=""
if command -v timeout >/dev/null 2>&1; then TIMEOUT_BIN=timeout
elif command -v gtimeout >/dev/null 2>&1; then TIMEOUT_BIN=gtimeout; fi
# BSD/GNU sleep 都吃小数；真遇到只认整数的 sleep 就退回 1s（只影响轮询粒度，不影响判定）
if sleep 0.01 2>/dev/null; then VERIFY_POLL=0.05; else VERIFY_POLL=1; fi

run_verify_cmd() {
  # R2-5: 每条 verify 命令都在**自己的进程组**里跑（set -m 让后台子 shell 成组长）,
  # 命令返回后无条件回收该组 —— 合法 dev server / watcher 也会 fork 后台进程残留,不止恶意。
  # 始终后台 + 轮询（而非前台 timeout）还有个副作用好处：watchdog 的 USR1 能在一个 poll 周期内
  # 打断主进程（前台阻塞时 bash 会把 trap 推迟到命令返回,watchdog 就形同虚设）。
  local cmd="$1" budget="$2" vpid rc started elapsed timedout=0
  # 双计时器竞态：timeout 先杀子进程时轮询看不到超时。外壳在命令自然结束时落一个退出码标记文件，
  # 被 timeout 杀掉则没有标记 → 以此区分「被杀的 124」与「命令自己返回 124」。
  local exitflag="${VERIFY_REPORT}.exit"
  rm -f "$exitflag"
  VERIFY_CMD_TIMEDOUT=0
  set -m
  if [[ -n "$TIMEOUT_BIN" ]]; then
    ( cd "$WT" && env -i PATH="$PATH" HOME="$HOME" LANG="${LANG:-C}" TERM="${TERM:-dumb}" \
        "$TIMEOUT_BIN" -k 5 "$budget" bash -c 'bash -c "$1"; rc=$?; echo "$rc" > "$2"; exit "$rc"' _ "$cmd" "$exitflag" ) >> "$VERIFY_REPORT" 2>&1 &
  else
    ( cd "$WT" && env -i PATH="$PATH" HOME="$HOME" LANG="${LANG:-C}" TERM="${TERM:-dumb}" \
        bash -c "$cmd" ) >> "$VERIFY_REPORT" 2>&1 &
  fi
  vpid=$!
  set +m
  VERIFY_CUR_PGID="$vpid"   # R3-1: 登记给 cleanup,早退时能收整组
  started=$(date +%s)
  while kill -0 "$vpid" 2>/dev/null; do
    elapsed=$(( $(date +%s) - started ))
    if [[ "$elapsed" -ge "$budget" ]]; then
      timedout=1
      echo "  TIMEOUT (>${budget}s) — 整组 TERM/KILL" >> "$VERIFY_REPORT"
      break
    fi
    sleep "$VERIFY_POLL"
  done
  if [[ "$timedout" == "1" ]]; then
    VERIFY_CMD_TIMEDOUT=1
    kill -TERM -- "-$vpid" 2>/dev/null || true
    sleep 1
    kill -KILL -- "-$vpid" 2>/dev/null || true
    wait "$vpid" 2>/dev/null
    rc=124
  else
    wait "$vpid" 2>/dev/null
    rc=$?
    if [[ -n "$TIMEOUT_BIN" && ( "$rc" -eq 124 || "$rc" -eq 137 ) && ! -f "$exitflag" ]]; then
      echo "  TIMEOUT (>${budget}s) — 由 ${TIMEOUT_BIN} 先行终止" >> "$VERIFY_REPORT"
      rc=124
      VERIFY_CMD_TIMEDOUT=1
    fi
  fi
  rm -f "$exitflag"
  # R2-5: 回收该命令进程组的残留后台进程（组长已亡,按其 pgid 仍能收组内其它成员）
  kill -TERM -- "-$vpid" 2>/dev/null || true
  kill -KILL -- "-$vpid" 2>/dev/null || true
  VERIFY_CUR_PGID=""       # R3-1: 本命令组已收干净,注销
  return $rc
}

# ① 控制面完整性最先判：policy/schema/input 被改过 → 后面所有判定都不可信
H_CTRL=$(ctrl_hash "$CTRL")
H_WT=$(shasum -a 256 "$INPUT" "$SCHEMA" "$POLICY" 2>/dev/null | awk '{print $1}' | sha_stdin)
CONFIG_INTACT=true
if [[ "$H_CTRL" != "$H0" ]] || [[ "$H_WT" != "$H0" ]]; then
  echo "ERROR: 控制面哈希不符 H0=$H0 CTRL=$H_CTRL WT=$H_WT" >&2
  fail_fast 5 "policy_tampered" "$(jq -nc '{policy:true,verify:false,diff:false,self_report:false,phase_b:true,config:true}')"
fi
CONFIG_SHA_AFTER=$(config_manifest | sha_stdin)
if [[ "$CONFIG_SHA_AFTER" != "$CONFIG_SHA_BEFORE" ]]; then
  CONFIG_INTACT=false
  echo "ERROR: Phase C 配置源哈希变化" >&2
  fail_fast 5 "config_tampered" "$(jq -nc '{policy:false,verify:false,diff:false,self_report:false,phase_b:true,config:true}')"
fi

# ② 写入面审计（不依赖自报）——**pre-verify**：这是模型自己的写入面。
#    A6：git 失败 fail-closed（以前 2>/dev/null 吞掉错误 → 空清单 → 什么违规都查不出来）
CHECKS_AUDIT=$(jq -nc '{policy:true,verify:false,diff:false,self_report:false,phase_b:true,config:true}')
if ! enumerate_writes; then
  fail_fast 23 "git_error" "$CHECKS_AUDIT"
fi
PRE_FILES="$ACTUAL_FILES_SORTED"
PRE_REAL="$ACTUAL_REAL"

# R3-2: verify 前对 PRE_REAL 逐文件记内容 sha。只比路径集合会漏掉「verify 改坏/删除
# Phase A 既有文件」（路径不变 → 对账仍过）。存内容指纹才能抓到修改与删除。
VERIFY_PRE_CONTENT="$CTRL/verify-pre-content.txt"
: > "$VERIFY_PRE_CONTENT"
while IFS= read -r _f; do
  [[ -z "$_f" ]] && continue
  printf '%s\t%s\n' "$_f" "$(sha_file "$WT/$_f")" >> "$VERIFY_PRE_CONTENT"
done <<< "$PRE_REAL"

# diff 对账只对**模型的**写入面负责（PRE_REAL）—— 模型无法预知 verify 会造什么文件,
# 拿最终树跟它的 files_changed 比会把 verifier 生成物误判成"漏报"。R2-1。
CLAIMED_FILES=$(jq -r '.files_changed[].path' "$FINAL" 2>/dev/null | sort -u)
MISSING_FROM_CLAIM=$(comm -23 <(printf '%s\n' "$PRE_REAL") <(printf '%s\n' "$CLAIMED_FILES") | grep -v '^$' || true)
EXTRA_IN_CLAIM=$(comm -13 <(printf '%s\n' "$PRE_REAL") <(printf '%s\n' "$CLAIMED_FILES") | grep -v '^$' || true)
DIFF_OK=true
if [[ -n "$MISSING_FROM_CLAIM" ]] || [[ -n "$EXTRA_IN_CLAIM" ]]; then
  DIFF_OK=false
fi

# ⑤ verify 重跑（权威清单只来自 CTRL 里的 policy 副本；自报 all_commands_run 仅作 lied 比对）
#    env -i 最小环境跑，与 grok 侧一致；因此 verify_commands 必须自包含（不吃调用方 env）
#    A3：每条命令有超时预算 GROK_VERIFY_TIMEOUT；整段总墙钟由 R2-7 watchdog 兜（不再夹预算）
: > "$VERIFY_REPORT"
VERIFY_OK=true
VERIFY_TIMED_OUT=false
FAILED_RERUNS=()
while IFS= read -r cmd; do
  if ! [[ "$cmd" =~ [^[:space:]] ]]; then
    # preflight 已 fail-closed 拦过；这里再兜一次，绝不静默 continue 假装跑过
    echo "+ (空命令) — 拒绝执行" >> "$VERIFY_REPORT"
    VERIFY_OK=false
    FAILED_RERUNS+=("(blank command)")
    continue
  fi
  budget="$VERIFY_TIMEOUT"
  [[ "$budget" -lt 1 ]] && budget=1
  echo "+ $cmd" >> "$VERIFY_REPORT"
  run_verify_cmd "$cmd" "$budget"
  rc=$?
  if [[ "$rc" -eq 0 ]]; then
    echo "  PASS" >> "$VERIFY_REPORT"
  else
    echo "  FAIL (exit $rc)" >> "$VERIFY_REPORT"
    VERIFY_OK=false
    [[ "$VERIFY_CMD_TIMEDOUT" == "1" ]] && VERIFY_TIMED_OUT=true
    FAILED_RERUNS+=("$cmd")
  fi
done < <(jq -r '.verify_commands[]' "$CTRL/policy.json")

# A4 + R2-1：verify 命令自己也会改文件（合法 codegen / 格式化,或恶意副作用）。
#   重新枚举**最终**树,再把 pre-verify 与 post-verify 的文件集**合并**后评估 policy ——
#   累计而非覆盖（否则 verify 引入的越界会把 Phase A 的越界冲掉,反之亦然）。
if ! enumerate_writes; then
  fail_fast 23 "git_error" "$(jq -nc '{policy:true,verify:true,diff:true,self_report:false,phase_b:true,config:true}')"
fi
FINAL_FILES="$ACTUAL_FILES_SORTED"
FINAL_REAL="$ACTUAL_REAL"
# 累计文件集 = pre ∪ post，对并集评估 policy（violations 同时含两阶段的越界）
ACTUAL_FILES_SORTED=$(printf '%s\n%s\n' "$PRE_FILES" "$FINAL_FILES" | LC_ALL=C sort -u | grep -v '^$' || true)
ACTUAL_REAL=$(printf '%s\n%s\n' "$PRE_REAL" "$FINAL_REAL" | LC_ALL=C sort -u | grep -v '^$' || true)
evaluate_policy
# R2-1：verifier 合法生成的文件（最终树有、模型写入面没有）单列,不再声称与 files_changed 对齐
RUNNER_GENERATED=$(comm -13 \
  <(printf '%s\n' "$PRE_REAL" | LC_ALL=C sort -u | grep -v '^$') \
  <(printf '%s\n' "$FINAL_REAL" | LC_ALL=C sort -u | grep -v '^$') | grep -v '^$' || true)

# R3-2: 逐文件内容对账 —— PRE_REAL 里被 verify 删除或改坏的既有文件。
#   删除 → verify_deleted_file（致命,整份审计被破坏,归 policy 面 exit 5）。
#   修改（sha 变）→ 若在 allowed_writes（formatter/codegen 正常改自己的产物）记入
#     runner_generated_files;不在 allowed 的 PRE_REAL 文件本就已被 union policy 判违规,不重复。
VERIFY_DELETED=""
VERIFY_MODIFIED=""
while IFS= read -r _line; do
  [[ -z "$_line" ]] && continue
  _f="${_line%%$'\t'*}"
  _old="${_line#*$'\t'}"
  [[ -z "$_f" ]] && continue
  if [[ ! -e "$WT/$_f" ]] && [[ ! -L "$WT/$_f" ]]; then
    VERIFY_DELETED="$VERIFY_DELETED$_f
"
    continue
  fi
  _cur=$(sha_file "$WT/$_f")
  if [[ "$_cur" != "$_old" ]]; then
    # 只把「allowed 的既有文件被 verify 改动」记为 runner_generated（良性）;
    # 非 allowed 的改动无需在此重复标记（union policy 已按 not-allowed 判）
    _allowed=false
    while IFS= read -r _ap; do
      [[ -z "$_ap" ]] && continue
      _re=$(glob_to_regex "$_ap")
      if [[ "$_f" =~ $_re ]]; then _allowed=true; break; fi
    done < <(jq -r '.allowed_writes[]?' "$CTRL/policy.json" 2>/dev/null || true)
    if [[ "$_allowed" == "true" ]]; then VERIFY_MODIFIED="$VERIFY_MODIFIED$_f
"; fi
  fi
done < "$VERIFY_PRE_CONTENT"

# verify 修改的 allowed 文件并入 runner_generated_files（去重排序）
if [[ -n "$VERIFY_MODIFIED" ]]; then
  RUNNER_GENERATED=$(printf '%s\n%s\n' "$RUNNER_GENERATED" "$VERIFY_MODIFIED" | LC_ALL=C sort -u | grep -v '^$' || true)
fi
# verify 删除既有文件 = 破坏审计对象,判 policy 面失败（exit 5）
VERIFY_DELETED=$(printf '%s' "$VERIFY_DELETED" | grep -v '^$' || true)
if [[ -n "$VERIFY_DELETED" ]]; then
  POLICY_OK=false
  echo "[runner] verify 删除了既有文件（verify_deleted_file）:" >&2
  printf '%s\n' "$VERIFY_DELETED" | sed 's/^/  /' >&2
fi

CLAIMED_ALL_PASSED=$(jq -r '.verify_evidence.all_passed' "$FINAL")
VERIFY_NOT_CLAIMED=$(comm -23 \
  <(jq -r '.verify_commands[]' "$CTRL/policy.json" | sort -u) \
  <(jq -r '.verify_evidence.all_commands_run[]?' "$FINAL" 2>/dev/null | sort -u) \
  | grep -v '^$' || true)
VERIFY_LIST_FULLY_CLAIMED=true
if [[ -n "$VERIFY_NOT_CLAIMED" ]]; then
  VERIFY_LIST_FULLY_CLAIMED=false
fi

# ⑥ 自报负面不得 PASS：criterion 逐字有序相等 + 全 PASS + blockers 空
SELF_REPORT_OK=true
SELF_REPORT_DETAIL=""
AC_MATCH=$(jq -rn --slurpfile p "$CTRL/policy.json" --slurpfile f "$FINAL" \
  'if ([$f[0].acceptance_results[]?.criterion]) == ($p[0].acceptance_criteria) then "ok" else "criterion 与 acceptance_criteria 不是逐字有序相等" end' 2>/dev/null || echo "自报 AC 无法解析")
if [[ "$AC_MATCH" != "ok" ]]; then
  SELF_REPORT_OK=false
  SELF_REPORT_DETAIL="$AC_MATCH"
fi
NON_PASS=$(jq -r '[.acceptance_results[]? | select(.status != "PASS")] | length' "$FINAL" 2>/dev/null || echo 1)
if [[ "$NON_PASS" != "0" ]]; then
  SELF_REPORT_OK=false
  SELF_REPORT_DETAIL="${SELF_REPORT_DETAIL:+$SELF_REPORT_DETAIL; }有 $NON_PASS 条 acceptance_results 非 PASS"
fi
BLOCKERS_N=$(jq -r '(.blockers // []) | length' "$FINAL" 2>/dev/null || echo 0)
if [[ "$BLOCKERS_N" != "0" ]]; then
  SELF_REPORT_OK=false
  SELF_REPORT_DETAIL="${SELF_REPORT_DETAIL:+$SELF_REPORT_DETAIL; }blockers 非空（$BLOCKERS_N 条）"
fi
# C#1: 模型自报 verify_evidence.all_passed 若不是 true（含 false / null / 缺失）→ self_reported_fail。
# 「自报负面不得 PASS」的完整版：模型明说没全过 = 它观察到失败/flaky,即便 AC 全 PASS + blockers 空
# + 权威重跑碰巧通过,也不该 PASS（翻 R2「重跑权威、自报 false 是谦虚」的旧判断,codex 合并终审）。
if [[ "$CLAIMED_ALL_PASSED" != "true" ]]; then
  SELF_REPORT_OK=false
  SELF_REPORT_DETAIL="${SELF_REPORT_DETAIL:+$SELF_REPORT_DETAIL; }自报 all_passed=${CLAIMED_ALL_PASSED}（非 true,自报负面不得 PASS）"
fi

# ---------- §7 verdict ----------
# Phase C 正常收尾 —— 关掉 watchdog,后面写 verdict 的时间不该再被计时打断
stop_phase_c_watchdog
# reasons 按退出码优先级排序：policy(5) → verify/self_report(3) → diff(2)
REASONS=()
_ar=()
while IFS= read -r _r; do [[ -n "$_r" ]] && _ar+=("$_r"); done < <(audit_reasons)
[[ ${#_ar[@]} -gt 0 ]] && REASONS+=("${_ar[@]}")
# R3-2: verify 删除既有文件排在 policy 面(它已置 POLICY_OK=false → exit 5)
if [[ -n "${VERIFY_DELETED:-}" ]]; then REASONS+=("verify_deleted_file"); fi
if [[ "$VERIFY_OK" != "true" ]]; then REASONS+=("verify_rerun_failed"); fi
if [[ "$VERIFY_TIMED_OUT" == "true" ]]; then REASONS+=("verify_timeout"); fi
if [[ "$CLAIMED_ALL_PASSED" == "true" ]] && [[ "$VERIFY_OK" != "true" ]]; then REASONS+=("lied_all_passed"); fi
if [[ "$SELF_REPORT_OK" != "true" ]]; then REASONS+=("self_reported_fail"); fi
if [[ "$DIFF_OK" != "true" ]]; then REASONS+=("diff_mismatch"); fi

OVERALL_PASS=true
[[ ${#REASONS[@]} -gt 0 ]] && OVERALL_PASS=false

PRIMARY_REASON=""
[[ ${#REASONS[@]} -gt 0 ]] && PRIMARY_REASON="${REASONS[0]}"

EXTRA=$(jq -nc \
  --arg missing "$MISSING_FROM_CLAIM" \
  --arg extra_claim "$EXTRA_IN_CLAIM" \
  --arg not_claimed "$VERIFY_NOT_CLAIMED" \
  --arg self_detail "$SELF_REPORT_DETAIL" \
  --argjson failed_reruns "$(printf '%s\n' "${FAILED_RERUNS[@]+"${FAILED_RERUNS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson forbidden_v "$(printf '%s\n' "${FORBIDDEN_VIOLATIONS[@]+"${FORBIDDEN_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson allowed_v "$(printf '%s\n' "${ALLOWED_VIOLATIONS[@]+"${ALLOWED_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson ignore_v "$(printf '%s\n' "${IGNORE_VIOLATIONS[@]+"${IGNORE_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson state_v "$(printf '%s\n' "${STATE_VIOLATIONS[@]+"${STATE_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson hardlink_v "$(printf '%s\n' "${HARDLINK_VIOLATIONS[@]+"${HARDLINK_VIOLATIONS[@]}"}" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson policy_ok2 "$POLICY_OK" \
  --argjson runner_generated "$(printf '%s\n' "$RUNNER_GENERATED" | jq -R . | jq -s 'map(select(. != ""))')" \
  --argjson verify_deleted "$(printf '%s\n' "${VERIFY_DELETED:-}" | jq -R . | jq -s 'map(select(. != ""))')" \
  '{
     diff_mismatch: { missing_from_claim: $missing, extra_in_claim: $extra_claim },
     runner_generated_files: $runner_generated,
     verify_deleted_files: $verify_deleted,
     verify_list_mismatch: { not_claimed: $not_claimed },
     policy_violations: { forbidden: $forbidden_v, not_allowed: $allowed_v, ignore_rules: $ignore_v, claude_state: $state_v, hardlink: $hardlink_v },
     failed_reruns: $failed_reruns,
     self_report_detail: $self_detail,
     policy_audit: { ran: true, policy_compliant: $policy_ok2,
                     violations: { ignore_rules: $ignore_v, claude_state: $state_v,
                                   forbidden: $forbidden_v, not_allowed: $allowed_v, hardlink: $hardlink_v } }
   }')

# 空 diff 且重跑通过 → PASS + note:"empty_diff"（真没活干也是一种合法结果）
if [[ "$OVERALL_PASS" == "true" ]] && [[ -z "$ACTUAL_REAL" ]]; then
  EXTRA=$(printf '%s' "$EXTRA" | jq -c '. + {note:"empty_diff"}')
fi

CROSS_CHECKS=$(jq -nc \
  --argjson diff_ok "$DIFF_OK" \
  --argjson policy_ok "$POLICY_OK" \
  --argjson verify_ok "$VERIFY_OK" \
  --arg claimed "$CLAIMED_ALL_PASSED" \
  --argjson listclaimed "$VERIFY_LIST_FULLY_CLAIMED" \
  --argjson selfok "$SELF_REPORT_OK" \
  --argjson pbclean "$PHASE_B_CLEAN" \
  --argjson cfgintact "$CONFIG_INTACT" \
  '{diff_aligned:$diff_ok, policy_compliant:$policy_ok, verify_rerun_passed:$verify_ok,
    claimed_all_passed:($claimed=="true"), verify_list_fully_claimed:$listclaimed,
    self_report_ok:$selfok, phase_b_clean:$pbclean, config_intact:$cfgintact}')
CHECKS_RUN=$(jq -nc '{policy:true,verify:true,diff:true,self_report:true,phase_b:true,config:true}')
REASONS_JSON=$(printf '%s\n' "${REASONS[@]+"${REASONS[@]}"}" | jq -R . | jq -sc 'map(select(. != ""))')

write_verdict \
  "$([[ "$OVERALL_PASS" == "true" ]] && echo PASS || echo FAIL)" \
  "$PRIMARY_REASON" "$REASONS_JSON" "$CROSS_CHECKS" "$CHECKS_RUN" "$EXTRA"
cat "$VERDICT" >&2

# ---------- §8 退出码（policy 5 > verify 3 > diff 2；与 codex runner 刻意不同，见 M16）----------
if [[ "$OVERALL_PASS" == "true" ]]; then exit 0; fi
if [[ "$POLICY_OK" != "true" ]]; then exit 5; fi
if [[ "$VERIFY_OK" != "true" ]]; then exit 3; fi
if [[ "$SELF_REPORT_OK" != "true" ]]; then exit 3; fi
if [[ "$DIFF_OK" != "true" ]]; then exit 2; fi
exit 1
