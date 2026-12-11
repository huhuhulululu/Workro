#!/usr/bin/env bash
# policy.sh — repo-policy.json 的唯一判定实现（lib.sh 与 console/resolve.sh 共用；bash 3.2 兼容；只定义函数，无副作用）
# repo_local_only <repo> → 打印 true|false：该仓是否 local_only（失败即关闭：policy 缺失 / 非对象 / jq 失败 / 仓根不存在或进不去一律 true）
# repo_allow_writers <repo> → 打印 local_only 仓额外允许的写者（allow_writers 数组，空格分隔；多键命中取并集；policy 不可用则空）
# 匹配口径：键为绝对路径 → 与仓根（git common dir 上级）及 repo 本身的 realpath 比，相等或位于该键之下（子目录、worktree、尾部斜杠均命中）；
#   否则当 owner/repo 与任一 remote 规整结果比；全部忽略大小写；仓无 remote 时键的 repo 名与仓根目录名相同也算命中；多键命中取 OR
# 策略文件路径：LEGION_REPO_POLICY（测试用，LEGION_ 前缀会被派发隔离写者 / VM 通道的 iso_env_lock 拒绝）优先，其次 CONSOLE_REPO_POLICY（控制台与既有测试沿用；
# 同样在 iso_env_lock 的拒绝名单里），都缺省则固定读同目录 ../console/repo-policy.json。生产派发 VM / 隔离写者时环境里这两个变量都不得出现。
_policy_file() { printf '%s' "${LEGION_REPO_POLICY:-${CONSOLE_REPO_POLICY:-${WORKRO_REPO_POLICY:-}}}"; }
# 读远端地址一律隔离调用者的 git 配置（ADR-046 第二轮）：不读系统 / 全局配置，清掉 GIT_CONFIG_* 与 GIT_DIR 等环境注入，
# 否则全局或环境里的 url.*.insteadOf 能把禁出机仓的地址改写成名单内的仓。仓库自己的 .git/config 仍会生效，
# 所以同时取「原始配置值」（config --local --no-includes）与「改写后的值」（remote get-url，含 --push），任一命中即算命中
_policy_git() {
  ( unset GIT_CONFIG GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT GIT_CONFIG_SYSTEM GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR \
          GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null exec git "$@" )
}
_policy_slug_norm() { tr '[:upper:]' '[:lower:]' | sed -E 's#/+$##; s#\.git$##; s#/+$##; s#^.*[:/]([^/:]+/[^/:]+)$#\1#'; }
# _repo_remote_slugs <repo> → 该仓各远端（fetch 与 push、原始与改写后）规整成的小写 owner/repo，每行一个，去重
#   一次 git 调用读出全部远端地址（原始配置值，含 include）与地址改写规则；只有存在改写规则时才逐个远端取改写后的值
_repo_remote_slugs() {
  local repo="$1" u all rw=""
  all=$(_policy_git -C "$repo" config --get-regexp '^(remote\..*\.(url|pushurl)|url\..*\.(insteadof|pushinsteadof))$' 2>/dev/null)
  case "$all" in url.*|*"
url."*)
    rw=$(_policy_git -C "$repo" remote 2>/dev/null | while IFS= read -r u; do
      [ -n "$u" ] || continue
      _policy_git -C "$repo" remote get-url --all "$u" 2>/dev/null
      _policy_git -C "$repo" remote get-url --push --all "$u" 2>/dev/null
    done) ;;
  esac
  printf '%s\n%s\n' "$all" "$rw" | awk '
    /^url\./ { next }
    { u = $0; if (u ~ /^remote\./) { sub(/^[^ ]+ /, "", u) } }
    u != "" {
      u = tolower(u); sub(/\/+$/, "", u); sub(/\.git$/, "", u); sub(/\/+$/, "", u)
      n = split(u, p, /[:\/]/)
      if (n >= 2 && p[n-1] != "" && p[n] != "") { s = p[n-1] "/" p[n]; if (!(s in seen)) { seen[s] = 1; print s } }
    }'
}
# _policy_slug_hits <owner/repo> → 命中这个仓库名的键（每行一个）。owner/repo 键忽略大小写直接比；
#   绝对路径键（ADR-046 第二轮）：读该路径下仓库的各远端（同样隔离），规整后含这个仓库名即命中，路径键与仓库名双向等价。
#   路径不存在、不是 git 仓库或读不到任何远端时，按保守处理：仓库名的 repo 段与该路径目录名相同（忽略大小写）也算命中，
#   设了 POLICY_WARN=1 时在 stderr 打一行 WARN（出机门设它；其他调用方静默，避免告警混进它们解析的输出）。只会多拒，不放宽任何判定
_policy_slug_hits() {
  local slug policy k nk sl
  slug=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  policy=$(_policy_file)
  # owner/repo 键：一次 jq 比完（忽略大小写）
  jq -r --arg s "$slug" 'keys[] | select((startswith("/") | not) and ascii_downcase == $s)' "$policy" 2>/dev/null || return 2
  while IFS= read -r k; do
    [ -n "$k" ] || continue
    sl=""
    [ -d "$k" ] && sl=$(_repo_remote_slugs "$k")
    if [ -n "$sl" ]; then
      printf '%s\n' "$sl" | grep -qxF -- "$slug" && printf '%s\n' "$k"
    else
      [ "${POLICY_WARN:-}" = 1 ] && printf 'WARN: policy: 路径键 %s 不存在或读不到远端，按目录名保守匹配仓库名\n' "$k" >&2
      nk=$(basename "${k%/}" | tr '[:upper:]' '[:lower:]')
      [ "${slug#*/}" = "$nk" ] && printf '%s\n' "$k"
    fi
  done <<EOK
$(jq -r 'keys[] | select(startswith("/"))' "$policy" 2>/dev/null)
EOK
  return 0
}
_policy_keys_hit() { # <repo> → 命中的键（每行一个）；policy 不可用时返回 rc 2
  local repo="$1" policy keys k nk m g root rn rp base origins o
  policy=$(_policy_file)
  [ -f "$policy" ] || return 2
  # 仓根不是可进入的目录（搬走、删除、空串）：路径与 remote 都无从比对，返回 rc 2 交由调用方失败即关闭
  [ -n "$repo" ] && [ -d "$repo" ] && (cd "$repo" 2>/dev/null) || return 2
  jq -e 'type=="object"' "$policy" >/dev/null 2>&1 || return 2
  keys=$(jq -r 'keys[]' "$policy" 2>/dev/null) || return 2
  g=$(_policy_git -C "$repo" rev-parse --git-common-dir 2>/dev/null) || g=""
  if [ -n "$g" ]; then
    case "$g" in /*) ;; *) g="$repo/$g" ;; esac
    root=$(dirname "$(cd "$g" 2>/dev/null && pwd -P)")
  else
    root=$(cd "$repo" 2>/dev/null && pwd -P)
  fi
  rp=$(cd "$repo" 2>/dev/null && pwd -P)
  rn=$(printf '%s' "$root" | tr '[:upper:]' '[:lower:]'); rp=$(printf '%s' "$rp" | tr '[:upper:]' '[:lower:]')
  base=$(basename "$root" | tr '[:upper:]' '[:lower:]')
  origins=$(_repo_remote_slugs "$repo")
  {
    while IFS= read -r k; do
      [ -n "$k" ] || continue
      m=0
      case "$k" in
        /*) nk=$(cd "$k" 2>/dev/null && pwd -P || printf '%s' "${k%/}"); nk=$(printf '%s' "$nk" | tr '[:upper:]' '[:lower:]')
            nk="${nk%/}"
            case "${rn}/" in "${nk}/"*) m=1 ;; esac
            case "${rp}/" in "${nk}/"*) m=1 ;; esac ;;
        *)  nk=$(printf '%s' "$k" | tr '[:upper:]' '[:lower:]')
            if [ -z "$origins" ] && [ "${nk#*/}" = "$base" ]; then m=1; fi ;;
      esac
      [ "$m" = 1 ] && printf '%s\n' "$k"
    done <<EOK
$keys
EOK
    # 每个远端仓库名再按仓库名口径查一遍（含路径键反查），保证同一仓库按路径与按仓库名判定一致
    printf '%s\n' "$origins" | while IFS= read -r o; do [ -n "$o" ] && _policy_slug_hits "$o"; done
  } | LC_ALL=C sort -u
  return 0
}
# _policy_flag <repo> <字段> → 打印 true|false：命中键里任一项该字段「不是布尔 false」即 true（失败即关闭：policy 不可用 / 命中项非对象 / 取值是 1、"yes"、null 等一律 true；键缺失才是 false）
_policy_flag() {
  local policy hits rc
  hits=$(_policy_keys_hit "$1"); rc=$?
  [ "$rc" = 0 ] || { echo true; return; }
  _policy_flag_hits "$hits" "$2"
}
# _policy_flag_hits <命中键（换行分隔）> <字段> → true|false，口径同 _policy_flag
_policy_flag_hits() {
  local policy hits="$1" k hit=false v
  policy=$(_policy_file)
  jq -e 'type=="object"' "$policy" >/dev/null 2>&1 || { echo true; return; }
  while IFS= read -r k; do
    [ -n "$k" ] || continue
    v=$(jq -r --arg k "$k" --arg f "$2" '.[$k] as $e | if ($e|type)!="object" then "true" elif ($e|has($f)|not) then "false" elif $e[$f]==false then "false" else "true" end' "$policy" 2>/dev/null) || v=true
    [ "$v" = false ] || hit=true
  done <<EOK
$hits
EOK
  echo "$hit"
}
repo_local_only() { _policy_flag "$1" local_only; }
repo_sensitive() { _policy_flag "$1" sensitive; }
# repo_writer_allowed <repo> <executor> → rc 0 允许 / 1 拒绝：local_only 仓只允许 claude-rw 与该仓 allow_writers 列出的写者
# （claude-rw 走 Claude 订阅与主脑同一信任边界；其余写者即使 location=local 也经外部网关 / 云端把仓内代码送出本机）
repo_writer_allowed() {
  local w
  [ "$(repo_local_only "$1")" = true ] || return 0
  [ "$2" = claude-rw ] && return 0
  for w in $(repo_allow_writers "$1"); do [ "$w" = "$2" ] && return 0; done
  return 1
}
# repo_policy_hint <repo> → 打印命中键里的 hint 文本（多键以「；」连接；policy 不可用或没有 hint 则空）。hint 只是提示，不改默认也不拦（设计稿 3.2）
repo_policy_hint() {
  local policy hits k out="" h
  policy=$(_policy_file)
  hits=$(_policy_keys_hit "$1") || return 0
  while IFS= read -r k; do
    [ -n "$k" ] || continue
    h=$(jq -r --arg k "$k" '.[$k] | if type=="object" and (.hint|type)=="string" then .hint else "" end' "$policy" 2>/dev/null)
    [ -z "$h" ] || out="${out:+${out}；}${h}"
  done <<EOK
$hits
EOK
  printf '%s' "$out"
}
# repo_cloud_listed <repo> → rc 0 = 仓在 cloud-lane.md「允许上云的仓库」表里（按 remote 规整成 owner/repo 与表第一列比，忽略大小写）；清单读不到按「不在」处理（只会多要一次确认）
# 清单位置：LEGION_CLOUD_LANE_FILE，其次 WORKRO_CLOUD_LANE_FILE（未设则按「不在」失败关闭）。出机通道（VM 写者、云端派发）经 repo_egress_verdict 把它当硬拦截用
repo_cloud_listed() {
  local o
  [ -n "${1:-}" ] && [ -d "$1" ] || return 1
  # 远端地址读取同样隔离调用者 git 配置（_repo_remote_slugs）：任一远端（原始或改写后）在清单里即算在
  while IFS= read -r o; do
    [ -n "$o" ] && repo_slug_listed "$o" && return 0
  done <<EOS
$(_repo_remote_slugs "$1")
EOS
  return 1
}
# repo_slug_listed <owner/repo> → rc 0 = 该仓库名在清单表第一列（忽略大小写）；清单读不到按「不在」
repo_slug_listed() {
  local f="${LEGION_CLOUD_LANE_FILE:-${WORKRO_CLOUD_LANE_FILE:-}}" o
  o=$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')
  [ -f "$f" ] && [ -n "$o" ] || return 1
  awk -F'|' -v o="$o" '{ x=tolower($2); gsub(/^[ \t]+/, "", x); gsub(/[ \t]+$/, "", x); if (x==o) f=1 } END { exit f ? 0 : 1 }' "$f"
}
# repo_egress_verdict <repo> → 打印 allow | local_only | not_listed，rc 0 仅当 allow：把整仓送出本机（VM 写者 cc-vmrun.sh、
# 云端派发 cursor-dispatch.sh / agy-dispatch.sh 经 scripts/lib/egress-gate.sh）的唯一判定（ADR-046）。
# 先 local_only（policy 不可用按 true，失败即关闭），再要求在上云清单内（清单读不到按「不在」）
repo_egress_verdict() {
  [ "$(repo_local_only "$1")" = false ] || { echo local_only; return 1; }
  repo_cloud_listed "$1" || { echo not_listed; return 1; }
  echo allow
}
# repo_egress_verdict_slug <owner/repo> → 同上，判定对象是仓库名本身（云端派发器只按仓库名派发）：不经任何会被 git 配置改写的命令，
# local_only 按 _policy_slug_hits（含路径键反查），清单按 repo_slug_listed；policy 不可用按 local_only（失败即关闭）
repo_egress_verdict_slug() {
  local policy hits
  policy=$(_policy_file)
  [ -f "$policy" ] && jq -e 'type=="object"' "$policy" >/dev/null 2>&1 || { echo local_only; return 1; }
  hits=$(_policy_slug_hits "$1") || { echo local_only; return 1; }
  [ "$(_policy_flag_hits "$hits" local_only)" = false ] || { echo local_only; return 1; }
  repo_slug_listed "$1" || { echo not_listed; return 1; }
  echo allow
}
repo_allow_writers() {
  local policy hits k out=""
  policy=$(_policy_file)
  hits=$(_policy_keys_hit "$1") || return 0
  while IFS= read -r k; do
    [ -n "$k" ] || continue
    out="$out $(jq -r --arg k "$k" '(.[$k].allow_writers // []) | if type=="array" then map(select(type=="string")) | join(" ") else "" end' "$policy" 2>/dev/null)"
  done <<EOK
$hits
EOK
  printf '%s' "${out# }"
}
