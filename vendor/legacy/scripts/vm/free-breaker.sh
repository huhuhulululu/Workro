#!/usr/bin/env bash
# free-breaker.sh : 免费档 VM 连续环境快败熔断公共库（脱敏收录自运维参考库）。
# 显式传参、不依赖调用方全局变量；完整保留锁（free-stagger）、错误分类与成功重置语义。
# 兼容 bash 3.2 / BSD 工具；依赖同目录 lease.sh 提供 _lease_lock / _lease_unlock。

if ! command -v _lease_lock >/dev/null 2>&1; then
  _FB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  # shellcheck disable=SC1091
  . "${_FB_DIR}/lease.sh"
fi

# 错误分类（针对 create 返回码）：
#   0 -> ok；2 -> abort（参数/出机策略，不计环境失败）；
#   3|4 -> skip_account（满额/冷却/单账户 401/403/429，不计全局环境失败）；
#   其余 -> env_fail（超时/5xx/未知/畸形 ID，计入全局环境快败熔断）。
free_breaker_classify_create() {
  case "${1:-}" in
    0) printf '%s' "ok" ;;
    2) printf '%s' "abort" ;;
    3|4) printf '%s' "skip_account" ;;
    *) printf '%s' "env_fail" ;;
  esac
}

_free_breaker_read() { # <state_file>（须持锁）；严格校验恰好两行及格式，异常 rc 2 失败关闭
  local bf="$1" l1="" l2="" extra="" ok=0 bytes="" t
  FREE_BREAKER_OPEN=0; FREE_BREAKER_TS=""
  if [ -L "$bf" ] || [ -d "$bf" ]; then return 2; fi
  [ -e "$bf" ] || return 0
  if [ ! -f "$bf" ] || [ ! -r "$bf" ] || [ ! -w "$bf" ]; then return 2; fi
  {
    if IFS= read -r l1 && IFS= read -r l2 && ! IFS= read -r extra && [ -z "$extra" ]; then ok=1; fi
  } < "$bf" 2>/dev/null || return 2
  [ "$ok" = 1 ] || return 2
  case "$l1" in ""|*[!0123456789]*) return 2 ;; esac
  [ "${#l1}" -le 18 ] || return 2
  if [ -n "$l2" ]; then
    case "$l2" in " "*|*" "|*"  "*|*[!0123456789" "]*) return 2 ;; esac
    for t in $l2; do [ "${#t}" -le 18 ] || return 2; done
  fi
  bytes=$(wc -c < "$bf" 2>/dev/null | tr -d '[:space:]') || return 2
  case "$bytes" in ""|*[!0123456789]*) return 2 ;; esac
  [ "$bytes" = "$((${#l1} + ${#l2} + 2))" ] || return 2
  FREE_BREAKER_OPEN=$((10#$l1)); FREE_BREAKER_TS="$l2"
  return 0
}

_free_breaker_write() { # <state_file> <open_until> <ts_list>（须持锁）
  local bf="$1" ou="$2" ts="$3" tf
  tf=$(mktemp "${bf}.XXXXXX" 2>/dev/null) || return 2
  if printf '%s\n%s\n' "$ou" "$ts" > "$tf" 2>/dev/null && mv -f "$tf" "$bf" 2>/dev/null; then return 0; fi
  rm -f "$tf" 2>/dev/null || true; return 2
}

# free_breaker_check <state_file> <lock_name> <now> [dry_run=0] [label=free-breaker]
# 熔断期内 rc 3；状态异常/锁失败 rc 2 失败关闭；过冷却期自动恢复 rc 0
free_breaker_check() {
  local bf="$1" lock_name="$2" now="$3" dry_run="${4:-0}" label="${5:-free-breaker}" ld rem rc=0
  if [ "$dry_run" = 1 ] && [ ! -e "$bf" ] && [ ! -L "$bf" ]; then return 0; fi
  case "$now" in ""|*[!0-9]*) now=$(date +%s) ;; *) now=$((10#$now)) ;; esac
  _lease_lock "$lock_name" || { echo "${label}: 熔断锁获取失败，拒绝溢出" >&2; return 2; }
  ld="$_LEASE_LOCK_FD"
  if ! _free_breaker_read "$bf"; then
    _lease_unlock "$ld"; echo "${label}: 熔断状态文件异常，拒绝溢出: ${bf}" >&2; return 2
  fi
  if [ "$FREE_BREAKER_OPEN" -gt 0 ]; then
    if [ "$now" -lt "$FREE_BREAKER_OPEN" ]; then
      rem=$((FREE_BREAKER_OPEN - now)); _lease_unlock "$ld"
      echo "${label}: 连续环境快败熔断中（剩余 ${rem}s），停止溢出" >&2; return 3
    fi
    [ "$dry_run" = 1 ] || _free_breaker_write "$bf" 0 "" || rc=2
  fi
  _lease_unlock "$ld"
  [ "$rc" = 0 ] || echo "${label}: 熔断状态恢复落盘失败，拒绝溢出" >&2
  return "$rc"
}

# free_breaker_record_env_fail <state_file> <lock_name> <now> <window> <threshold> <cooldown> [label=free-breaker]
# 记录 1 次环境快败，窗口内满阈值置冷却截止；记录失败时告警并失败关闭 rc 2
free_breaker_record_env_fail() {
  local bf="$1" lock_name="$2" now="$3" window="$4" threshold="$5" cooldown="$6" label="${7:-free-breaker}"
  local ld t age kept="" cnt=0 ou=0
  case "$now" in ""|*[!0-9]*) now=$(date +%s) ;; *) now=$((10#$now)) ;; esac
  _lease_lock "$lock_name" || { echo "${label}: 熔断锁获取失败，无法记录环境快败，停止本轮溢出" >&2; return 2; }
  ld="$_LEASE_LOCK_FD"
  if ! _free_breaker_read "$bf"; then
    _lease_unlock "$ld"; echo "${label}: 熔断状态读取失败，无法记录环境快败，停止本轮溢出: ${bf}" >&2; return 2
  fi
  [ "$FREE_BREAKER_OPEN" -le "$now" ] && FREE_BREAKER_OPEN=0 || ou="$FREE_BREAKER_OPEN"
  for t in $FREE_BREAKER_TS; do
    age=$((now - 10#$t)); [ "$age" -ge 0 ] || age=0
    if [ "$age" -lt "$window" ]; then kept="${kept} $((10#$t))"; cnt=$((cnt + 1)); fi
  done
  kept="${kept# }"; kept="${kept:+${kept} }${now}"; cnt=$((cnt + 1))
  if [ "$cnt" -ge "$threshold" ]; then
    [ $((now + cooldown)) -le "$ou" ] || ou=$((now + cooldown))
  fi
  if ! _free_breaker_write "$bf" "$ou" "$kept"; then
    _lease_unlock "$ld"; echo "${label}: 熔断状态落盘失败，无法记录环境快败，停止本轮溢出: ${bf}" >&2; return 2
  fi
  if [ "$cnt" -ge "$threshold" ]; then
    echo "${label}: ${window}s 内连续 ${cnt} 次环境快败，触发全局熔断（冷却 ${cooldown}s）" >&2
  fi
  _lease_unlock "$ld"
}

# free_breaker_reset <state_file> <lock_name>
# 成功运行仅重置连续环境快败计数，绝不缩短活跃熔断冷却期
free_breaker_reset() {
  local bf="$1" lock_name="$2" ld
  [ -f "$bf" ] && [ ! -L "$bf" ] || return 0
  _lease_lock "$lock_name" || return 0
  ld="$_LEASE_LOCK_FD"
  if _free_breaker_read "$bf" && [ -n "$FREE_BREAKER_TS" ]; then
    _free_breaker_write "$bf" "$FREE_BREAKER_OPEN" "" || true
  fi
  _lease_unlock "$ld"
}
