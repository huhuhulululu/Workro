#!/usr/bin/env bash
# egress-gate.sh — 云端派发的出机门（cursor-dispatch.sh / agy-dispatch.sh 共用；只定义函数，无副作用；bash 3.2 兼容；ADR-046）
#
# egress_gate <仓库标识> <repo-policy.json> <cloud-lane.md> [必须存在的策略键，空格分隔]
#   rc 0 放行 / rc 1 拒绝。总是设置：
#     EGRESS_VERDICT  allow | deny
#     EGRESS_REASON   allow | local_only | not_listed | policy_unavailable | policy_abnormal | lane_unavailable | unresolvable
#     EGRESS_DETAIL   一行中文说明：归一化结果、命中哪条策略、怎么查
#     EGRESS_SLUG     仓库名写法时：归一化后的小写 owner/repo（调用方随后实际使用的仓库必须与它一致）；本机路径写法时为空
#     EGRESS_PATH     本机路径写法时：物理路径；否则为空
#     EGRESS_WARN     判定过程中的告警（例如路径键读不到远端、按目录名保守匹配），可为空
#   判定只有 scripts/legion/policy.sh 一处：仓库名用 repo_egress_verdict_slug（不经任何会被 git 配置改写的命令），
#   本机路径用 repo_egress_verdict（VM 写者 cc-vmrun.sh 用的同一个函数；读远端时隔离调用者 git 配置，原始值与改写值都查）。
#
# 仓库标识的写法：
#   owner/repo；https://github.com/owner/repo(.git)(/)，也认 http://、ssh://（含可选用户）github.com[:端口]/、git://、github.com/…、www.github.com；
#   SCP 风格 github.com:owner/repo(.git)；以 / ./ ../ ~ 开头的本机路径（取物理路径，符号链接、子目录、尾斜杠归到同一仓根）。
#   其余写法（别的主机、多余路径段、.. 段、空白、空串、含换行或其他控制字符的原始值）一律当作无法归一化，拒绝。
#
# 失败即关闭：策略文件缺失、不是 JSON 对象、是空对象、条目类型不对、缺少调用方要求的条目，上云清单缺失，
#   policy.sh 缺失，标识无法归一化，一律拒绝。
# 适用范围与局限（ADR-046 第二轮如实写明）：门受 HOME（清单缺省位置）、PATH（git / jq / python3 的解析）、TMPDIR 影响；
#   策略与清单路径由调用方显式传入，并覆盖 policy.sh 的同名变量。上云清单在仓库之外，任何能写文件的会话都能改，
#   所以这道门防误操作，不防已被注入、能写本机文件的代理。
EGRESS_GATE_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
EGRESS_POLICY_SH="${EGRESS_GATE_HERE}/../legion/policy.sh"

_egress_set() { EGRESS_VERDICT="$1"; EGRESS_REASON="$2"; EGRESS_DETAIL="$3"; }

# egress_slug <标识> → 打印小写 owner/repo；不是 GitHub 仓库写法则 rc 1
egress_slug() {
  local s re seg o r
  # 先查原始值：命令替换会吞掉尾部换行，归一化之后再查就漏了
  case "$1" in *[[:space:]]*|*[[:cntrl:]]*|"") return 1 ;; esac
  s=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$s" in *[[:space:]]*|*[[:cntrl:]]*|"") return 1 ;; esac
  while :; do case "$s" in */) s="${s%/}" ;; *) break ;; esac; done
  s="${s%.git}"
  while :; do case "$s" in */) s="${s%/}" ;; *) break ;; esac; done
  seg='([a-z0-9_][a-z0-9._-]*)/([a-z0-9_][a-z0-9._-]*)'
  re="^((https?|ssh|git)://([^/@]+@)?(www\\.)?github\\.com(:[0-9]+)?/|([^/@:]+@)?github\\.com:|(www\\.)?github\\.com/)?${seg}\$"
  [[ "$s" =~ $re ]] || return 1
  o="${BASH_REMATCH[8]}"; r="${BASH_REMATCH[9]}"
  case "$o/$r" in *..*) return 1 ;; esac
  [ -n "$o" ] && [ -n "$r" ] || return 1
  printf '%s/%s' "$o" "$r"
}

# _egress_policy_sane <策略文件> <必须存在的键…> → rc 0 正常；否则打印原因、rc 1
#   异常：空对象；任一条目不是对象；任一条目的 local_only 存在但不是布尔；缺少调用方要求的条目（条目须是对象、local_only 是布尔）。
#   所有条目 local_only 都是 false 是合法状态（用户可以允许全部上云），不算异常
_egress_policy_sane() {
  local policy="$1" req="$2" k
  jq -e 'type=="object" and length > 0' "$policy" >/dev/null 2>&1 || { printf '策略是空对象或不是 JSON 对象'; return 1; }
  jq -e 'all(.[]; type=="object" and ((has("local_only") | not) or (.local_only | type) == "boolean"))' "$policy" >/dev/null 2>&1 ||
    { printf '有条目不是对象，或 local_only 不是布尔'; return 1; }
  for k in $req; do
    jq -e --arg k "$k" '(.[$k] | type) == "object" and (.[$k].local_only | type) == "boolean"' "$policy" >/dev/null 2>&1 ||
      { printf '策略缺少已知条目 %s' "$k"; return 1; }
  done
  return 0
}

egress_gate() {
  local ident="${1:-}" policy="${2:-}" lane="${3:-}" req="${4:-}" dir="" slug="" v hits path why wf shown
  EGRESS_SLUG=""; EGRESS_PATH=""; EGRESS_WARN=""
  _egress_set deny unresolvable "出机门：未给仓库标识"
  [ -n "$ident" ] || return 1
  case "$ident" in *[[:cntrl:]]*)   # 换行等控制字符：命令替换会吞掉尾部换行，两种写法都可能被归一化成别的仓库
    _egress_set deny unresolvable "出机门：仓库标识含换行或其他控制字符，拒绝"; return 1 ;; esac
  if [ -z "$policy" ] || [ ! -f "$policy" ] || ! jq -e 'type=="object"' "$policy" >/dev/null 2>&1; then
    _egress_set deny policy_unavailable "出机门：策略文件 ${policy:-<未给>} 读不到或不是 JSON 对象，失败即关闭（查：jq . ${policy:-<策略文件>}）"
    return 1
  fi
  if ! why=$(_egress_policy_sane "$policy" "$req"); then
    _egress_set deny policy_abnormal "出机门：策略文件 ${policy} 内容异常（${why}），按失败即关闭拒绝（查：jq . ${policy}）"
    return 1
  fi
  if [ -z "$lane" ] || [ ! -f "$lane" ]; then
    _egress_set deny lane_unavailable "出机门：上云清单 ${lane:-<未给>} 不存在，失败即关闭（清单是 cloud-lane.md「上云指派」表）"
    return 1
  fi
  if [ ! -f "$EGRESS_POLICY_SH" ]; then
    _egress_set deny policy_unavailable "出机门：缺 ${EGRESS_POLICY_SH}，失败即关闭"
    return 1
  fi
  # shellcheck disable=SC1090
  . "$EGRESS_POLICY_SH" || { _egress_set deny policy_unavailable "出机门：加载 policy.sh 失败，失败即关闭"; return 1; }
  wf=$(mktemp "${TMPDIR:-/tmp}/egress-gate.XXXXXX") || { _egress_set deny unresolvable "出机门：建临时文件失败，失败即关闭"; return 1; }
  case "$ident" in
    /*|./*|../*|.|..|"~"|"~/"*)
      path="$ident"
      case "$path" in "~") path="$HOME" ;; "~/"*) path="$HOME/${path#\~/}" ;; esac
      dir=$(cd "$path" 2>/dev/null && pwd -P) || dir=""
      if [ -z "$dir" ]; then
        rm -f "$wf"
        _egress_set deny unresolvable "出机门：本机路径 ${ident} 不存在或进不去，无法归一化，拒绝"
        return 1
      fi
      EGRESS_PATH="$dir"; shown="$dir"
      v=$(POLICY_WARN=1 LEGION_REPO_POLICY="$policy" LEGION_CLOUD_LANE_FILE="$lane" repo_egress_verdict "$dir" 2>"$wf")
      hits=$(LEGION_REPO_POLICY="$policy" _policy_keys_hit "$dir" 2>>"$wf" | paste -sd, -) ;;
    *)
      slug=$(egress_slug "$ident") || slug=""
      if [ -z "$slug" ]; then
        rm -f "$wf"
        _egress_set deny unresolvable "出机门：仓库标识 ${ident} 不是可识别的 GitHub 仓库写法（owner/repo、https/ssh 地址）或本机绝对路径，拒绝"
        return 1
      fi
      EGRESS_SLUG="$slug"; shown="$slug"
      v=$(POLICY_WARN=1 LEGION_REPO_POLICY="$policy" LEGION_CLOUD_LANE_FILE="$lane" repo_egress_verdict_slug "$slug" 2>"$wf")
      hits=$(LEGION_REPO_POLICY="$policy" _policy_slug_hits "$slug" 2>>"$wf" | paste -sd, -) ;;
  esac
  EGRESS_WARN=$(LC_ALL=C sort -u "$wf" 2>/dev/null | paste -sd';' -)
  rm -f "$wf"
  case "$v" in
    allow)
      _egress_set allow allow "出机门：放行 ${shown}（非 local_only，且在上云清单 ${lane##*/} 内）"
      return 0 ;;
    not_listed)
      _egress_set deny not_listed "出机门：${shown} 不在上云清单（${lane}「上云指派」表）里，拒绝；能否上云由用户指派，指派后记入该表（查：grep -in '${slug:-<owner/repo>}' ${lane}）"
      return 1 ;;
    *)
      _egress_set deny local_only "出机门：${shown} 命中 ${policy} 的 local_only 策略（键：${hits:-<策略不可用，按失败即关闭>}），只在本机处理，拒绝（查：jq '.[\"${hits%%,*}\"]' ${policy}）"
      return 1 ;;
  esac
}
