#!/usr/bin/env bash
# lease.sh: 账户槽位租约（可 source，也可直接执行）。bash 3.2 / BSD 工具兼容。
#
# 目录：$VM_STATE/leases/<账户>/<槽位>.d      每个槽位是一个目录，mkdir 成功即占有
#       $VM_STATE/locks/<账户>.lock           账户级跨进程锁文件（常驻不删；内核 flock，持锁进程退出即释放）
#       $VM_STATE/cooldown/<账户>              冷却截止的 epoch 秒（429 后写入）
# 租约目录里每个字段一个小文件：account slot cmd started pid owner state sent idem vmname vm_id op_id del_idem
#   owner: 不可复用的所有权标识（pid + 随机数），改字段与释放都要核对，防止误动别人刚重建的同名槽位
#   state: reserved（未发请求）| unknown（请求已发出，结果未知，仍占槽位）| creating（已拿到 machineId，创建操作未完成）
#          | active（创建操作 succeeded）| failed（创建操作 failed，待删机器）| deleting（删除已受理，操作未完成）
# 接口形状：创建与删除都返回 202 操作对象，顶层 id 是操作 ID（op_...），machineId 才是机器 ID（m_...）。
#   依据 tests/fixtures/instabox/llms-2026-11.txt 的 "Machines / Create a machine"（约 3193 行）、
#   "Machines / Delete a machine"（约 3326 行）与 "Operations / Get an operation"（约 3953 行）。
# 规则：
#   - 有效上限 = min(档次上限, manual_cap)；账户来自 shared.json（只读；写入只经控制台进程）。manual_cap 缺失按 1 保守处理。
#   - 占用数（含结果未知的预约）不超过有效上限；超出的排队，有空位就接上（lease_acquire 带等待秒数）。
#   - 槽位检查、回收、分配全程持账户锁；回收是原子 rename（mv 成功者独占清理），不再 rm -rf 原路径。
#   - 结果未知的预约（sent=1 且无 vm_id）先占住槽位，不因进程死亡而回收，交给 vm-reap 对账后 lease_release。
#   - 只有「尚未发请求（sent=0）且持有进程已死」的槽位，或建目录后未写完字段超过 1 分钟的残骸，才会被自动回收。
#   - sent=1 只在本地预检（仓策略、基址、key）全部通过之后才落盘；预检失败 = 确认未发送，租约保持 reserved/sent=0。
#   - 创建只有操作 succeeded 才算成功；failed 先按 machineId 删机器，删净才释放；未知一律 rc 5 保留租约。
#   - 删除只有操作 succeeded，或 404（机器 ID 已确认是 m_ 开头）才释放槽位；failed 与未知都保留租约。
#   - 删除遇到 409 且 error.code 为 operation_conflict：等 error.operationId 那个操作结束（vm_wait_op），再用新的幂等键重试一次。
#     第一次删除、等冲突操作、第二次删除共用同一个截止时间。
#   - 建机与其失败后的善后各有一段时限：善后重新武装一整段，不与建机共用。
#   - 429：冷却文件记 now + retryAfterSeconds（账户锁内取较大者），期间该账户不再分配。
# 返回码：0 成功 / 3 无可用槽位（含全部账户冷却、无账户） / 4 API 明确拒绝（已释放槽位） / 5 结果未知（槽位保留）/ 2 配置错误（确认未发请求）
#   明确拒绝只认 400 401 403 404 422 429；409、408 与其余状态码一律按结果未知处理。

_LEASE_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$_LEASE_HERE/instabox-api.sh"

LEASE_ACCOUNT=""; LEASE_SLOT=""; LEASE_DIR=""; LEASE_OWNER=""
_LEASE_LOCK_DIR=""

lease_root() {
  local st
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  printf '%s/leases' "$st"
}
lease_accounts() {
  local sp
  sp=$(vm_shared_path) && [ -n "$sp" ] || return 2
  jq -r '.instabox.accounts[]?.id // empty' "$sp" 2>/dev/null
}

lease_effective_cap() { # <账户> → 打印整数（账户不存在 0；配置或状态目录非法 rc 2）
  local acct="$1" tiers sp v
  tiers=$(_vm_state_path "${VM_TIERS:-}" "$_LEASE_HERE/../console/instabox-tiers.json") && [ -n "$tiers" ] || return 2
  sp=$(vm_shared_path) && [ -n "$sp" ] || return 2
  vm_acct_ok "$acct" && [ -f "$sp" ] && [ -f "$tiers" ] || { echo 0; return 0; }
  v=$(jq -r --arg id "$acct" --slurpfile t "$tiers" '
      [.instabox.accounts[]? | select(.id==$id)][0] as $a
      | if $a == null then 0 else
          (($t[0].tiers[$a.tier].cap // 0) | if type=="number" then . else 0 end) as $tc
          | (if ($a.manual_cap|type)=="number" then $a.manual_cap else 1 end) as $mc
          | ([$tc, $mc] | min | floor | if . < 0 then 0 else . end)
        end' "$sp" 2>/dev/null)
  case "$v" in ""|*[!0-9]*) v=0 ;; esac
  echo "$v"
}

_lease_pid_dead() { # <pid> → rc 0 = 进程不存在
  case "$1" in ""|*[!0-9]*) return 1 ;; esac
  ! kill -0 "$1" 2>/dev/null
}

_lease_token() { # <真实 pid>
  printf '%s.%s%s.%s' "${1:-$$}" "$RANDOM" "$RANDOM" "$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
}

# 真实 pid：bash 3.2 没有 BASHPID，而 $$ 在 worker & 与子 shell 里仍是父 shell 的 pid。
# 让 sh 直接由当前进程 fork（重定向到文件，不经 $(...)），它的 PPID 就是当前进程自己。结果放 _LEASE_SELF_PID。
# 不能写成 x=$(_lease_selfpid)：命令替换会多一层子 shell。
_LEASE_SELF_PID=""
_lease_selfpid() {
  local st f p=""
  if st=$(vm_state_dir) && [ -n "$st" ]; then
    mkdir -p "$st" 2>/dev/null
    if f=$(mktemp "$st/.selfpid.XXXXXX" 2>/dev/null); then
      sh -c 'echo $PPID' > "$f" 2>/dev/null
      p=$(cat "$f" 2>/dev/null); rm -f "$f"
    fi
  fi
  case "$p" in ""|*[!0-9]*) p="$$" ;; esac
  _LEASE_SELF_PID="$p"
}

# ---------- 账户级跨进程锁（内核文件锁）----------
# 选型：python3 -I -B 的 fcntl.flock，而不是 /usr/bin/lockf。理由：lockf(1) 只能包住一条命令，
# 而本文件的临界区是跨多个 shell 函数调用的读改写，必须在 shell 里持锁；flock 锁在「打开文件描述」上，
# 所以做法是 shell 用 exec 打开锁文件得到一个 fd，再让 python 子进程对这个 fd 加锁/解锁（锁属于 shell 的描述，不随 python 退出而释放）。
# 持锁进程退出（含 kill -9）时内核关闭其 fd，锁随之释放，不需要任何判死、抢占、破锁或残骸清理。
# 锁文件 locks/<名>.lock 常驻不删。若该路径是目录或符号链接（旧版遗留），拒绝并提示人工清理，不自动删除。
# 后台 worker：子进程会继承 fd；父进程 _lease_unlock 用 LOCK_UN 作用在共享的描述上，对所有持有者一并释放。
# 若父进程在持锁期间 fork worker，worker 应先调 _lease_lock_forget 关闭继承来的 fd，避免父进程被杀后 worker 仍占着锁。
_LEASE_LOCK_FD=""
_LEASE_LOCK_PY='
import fcntl, sys, time
fd = int(sys.argv[1])
if sys.argv[2] == "un":
    fcntl.flock(fd, fcntl.LOCK_UN)
    sys.exit(0)
end = time.monotonic() + float(sys.argv[3])
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except OSError:
        if time.monotonic() >= end:
            sys.exit(1)
        time.sleep(0.02)
'
_lease_lock() { # <锁名> → rc 0 持锁（fd 放 _LEASE_LOCK_FD）；超时 rc 1；锁路径是目录或符号链接或状态目录非法 rc 2
  local st f n secs
  _LEASE_LOCK_FD=""
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  mkdir -p "$st/locks" 2>/dev/null || return 1
  f="$st/locks/$1.lock"
  if [ -d "$f" ] || [ -L "$f" ]; then
    echo "lease: 锁路径 $f 是目录或符号链接（旧版遗留），请人工清理后重试" >&2
    return 2
  fi
  n=20
  while [ "$n" -lt 60 ]; do
    ( : <&"$n" ) 2>/dev/null || break
    n=$((n + 1))
  done
  [ "$n" -lt 60 ] || return 1
  eval "exec $n>>\"\$f\"" 2>/dev/null || return 1
  secs=$(awk -v t="${VM_LOCK_TRIES:-300}" 'BEGIN { printf "%.2f", t * 0.05 }')
  if python3 -I -B -c "$_LEASE_LOCK_PY" "$n" lock "$secs" 2>/dev/null; then
    _LEASE_LOCK_FD="$n"
    return 0
  fi
  eval "exec $n>&-"
  return 1
}
_lease_unlock() { # <fd>：解锁并关闭
  local n="$1"
  case "$n" in ""|*[!0-9]*) return 0 ;; esac
  python3 -I -B -c "$_LEASE_LOCK_PY" "$n" un 2>/dev/null
  eval "exec $n>&-"
  return 0
}
_lease_lock_forget() { # <fd>：worker 在子进程里关闭继承来的锁 fd（不解锁，父进程的持有不受影响）
  case "${1:-}" in ""|*[!0-9]*) return 0 ;; esac
  eval "exec $1>&-"
  return 0
}

lease_get() { # <字段> [目录]
  local d="${2:-$LEASE_DIR}"
  [ -f "$d/$1" ] && cat "$d/$1" 2>/dev/null
  return 0
}
# 当前租约是否仍属于本进程持有的 owner（槽位被回收后又被别人重建时为假）
_lease_owned() {
  [ -n "$LEASE_OWNER" ] && [ -d "$LEASE_DIR" ] && [ "$(cat "$LEASE_DIR/owner" 2>/dev/null)" = "$LEASE_OWNER" ]
}
lease_set() { # <字段> <值>：唯一临时文件 + rename；owner 不符不写
  local t
  [ -d "$LEASE_DIR" ] || return 1
  [ "$1" = owner ] || _lease_owned || return 1
  t=$(mktemp "$LEASE_DIR/.tmp.XXXXXX") || return 1
  if printf '%s\n' "$2" > "$t" && mv -f "$t" "$LEASE_DIR/$1"; then return 0; fi
  rm -f "$t"; return 1
}

# 冷却：账户锁内读改写，只会变长不会变短
lease_cooldown_set() { # <账户> <秒>
  local acct="$1" secs="$2" st until cur f t ld rc=0
  vm_acct_ok "$acct" || return 2
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  case "$secs" in ""|*[!0-9]*) secs=30 ;; esac
  [ "${#secs}" -le 5 ] || secs=3600
  until=$(( $(date +%s) + secs ))
  f="$st/cooldown/$acct"
  mkdir -p "$(dirname "$f")" || return 2
  _lease_lock "$acct.cd" || return 2
  ld="$_LEASE_LOCK_FD"
  cur=$(cat "$f" 2>/dev/null); case "$cur" in ""|*[!0-9]*) cur=0 ;; esac
  if [ "$cur" -lt "$until" ]; then
    t=$(mktemp "$f.XXXXXX") || { _lease_unlock "$ld"; return 2; }
    if printf '%s\n' "$until" > "$t" && mv -f "$t" "$f"; then :; else rm -f "$t"; rc=2; fi
  fi
  _lease_unlock "$ld"
  return "$rc"
}
lease_cooling() { # <账户> → rc 0 = 仍在冷却或隔离；状态目录非法 rc 2
  local st cur now f
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  now=$(date +%s)
  for f in cooldown quarantine; do
    cur=$(cat "$st/$f/$1" 2>/dev/null)
    case "$cur" in ""|*[!0-9]*) ;; *) [ "$now" -lt "$cur" ] && return 0 ;; esac
  done
  return 1
}
_lease_is_free() { [ "$(vm_account_field "${1:-}" tier 2>/dev/null)" = free ]; }
_lease_free_cap() {
  local c="${VM_FREE_MAX_LIVE:-2}"
  case "$c" in ""|*[!0-9]*) c=2 ;; esac
  [ "$c" -le 3 ] || c=3; printf '%s' "$c"
}
_lease_machine_write() { # <mid> <acct> [ttl]：写 machines/<mid>（免费档附第 2 行过期 epoch）
  local mid="$1" acct="$2" ttl="${3:-${VM_DELETE_AFTER:-5400}}" st dir
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  case "$ttl" in ""|*[!0-9]*) ttl=5400 ;; *) ttl=$((10#$ttl)); [ "$ttl" -gt 0 ] || ttl=5400 ;; esac
  dir="$st/machines"; mkdir -p "$dir" || return 1
  if _lease_is_free "$acct"; then
    printf '%s\n%s\n' "$acct" "$(( $(date +%s) + ttl ))" > "$dir/$mid"
  else
    printf '%s\n' "$acct" > "$dir/$mid"
  fi
}
_lease_machine_expired() { # <文件路径> [now] → rc 0 已过期并已删；rc 1 仍存活/失败关闭
  local p="$1" now="${2:-$(date +%s)}" exp mt stale="${VM_MACHINE_STALE_SECS:-5400}"
  case "$now" in ""|*[!0-9]*) return 1 ;; esac
  now=$((10#$now))
  exp=$(sed -n '2p' "$p" 2>/dev/null)
  case "$exp" in
    ""|*[!0-9]*)
      case "$stale" in ""|*[!0-9]*) stale=5400 ;; *) stale=$((10#$stale)); [ "$stale" -gt 0 ] || stale=5400 ;; esac
      mt=$(stat -c %Y "$p" 2>/dev/null || stat -f %m "$p" 2>/dev/null)
      case "$mt" in ""|*[!0-9]*) return 1 ;; esac
      [ $((now - 10#$mt)) -ge "$stale" ] || return 1
      rm -f "$p" 2>/dev/null || true; return 0 ;;
    *)
      exp=$((10#$exp))
      [ "$exp" -gt 0 ] && [ "$now" -ge "$exp" ] || return 1
      rm -f "$p" 2>/dev/null || true; return 0 ;;
  esac
}
_lease_free_live_count() {
  local st d mid seen="" cnt=0 now
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  now=$(date +%s)
  for d in "$st/machines"/*; do
    [ -f "$d" ] || continue; mid=$(basename "$d")
    case "$mid" in m_*) ;; *) continue ;; esac
    _lease_is_free "$(sed -n '1p' "$d" 2>/dev/null)" || continue
    _lease_machine_expired "$d" "$now" && continue
    cnt=$((cnt + 1)); seen="${seen}|${mid}|"
  done
  for d in "$st/leases"/*/*.d "$st/creating"/c.*; do
    [ -d "$d" ] && [ "$d" != "${LEASE_DIR:-}" ] && [ "$(cat "$d/sent" 2>/dev/null)" = 1 ] || continue
    _lease_is_free "$(cat "$d/account" 2>/dev/null)" || continue
    mid=$(cat "$d/vm_id" 2>/dev/null)
    case "$seen" in *"|${mid}|"*) [ -n "$mid" ] && continue ;; esac
    cnt=$((cnt + 1))
  done
  printf '%s' "$cnt"
}
_lease_file_sig() { # <路径> → "<ino>:<mtime>:<acct>:<exp>"（拒绝符号链接）
  local p="$1" ino mt
  [ -f "$p" ] && [ ! -L "$p" ] || return 1
  ino=$(stat -c %i "$p" 2>/dev/null || stat -f %i "$p" 2>/dev/null)
  mt=$(stat -c %Y "$p" 2>/dev/null || stat -f %m "$p" 2>/dev/null)
  case "$ino$mt" in ""|*[!0-9]*) return 1 ;; esac
  printf '%s:%s:%s:%s' "$ino" "$mt" "$(sed -n '1p' "$p" 2>/dev/null)" "$(sed -n '2p' "$p" 2>/dev/null)"
}
_lease_free_inflight_mids() { # <state_dir> → "|mid|..."（所有在途 sent/creating 引用的 vm_id）
  local st="$1" d snt stv mid out="|"
  for d in "$st/leases"/*/*.d "$st/creating"/c.*; do
    [ -d "$d" ] || continue
    snt=$(cat "$d/sent" 2>/dev/null); stv=$(cat "$d/state" 2>/dev/null)
    if [ "$snt" = 1 ] || [ "$stv" = creating ] || [ "$stv" = unknown ] || [ "$stv" = deleting ]; then
      mid=$(cat "$d/vm_id" 2>/dev/null); [ -n "$mid" ] && out="${out}${mid}|"
    fi
  done
  printf '%s' "$out"
}
_lease_reconcile_fresh() { # <acct> → rc 0 近期已对账（合并并发/短窗触发，跳过 GET）
  local ttl="${VM_FREE_RECONCILE_TTL:-15}" st ts
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  case "$ttl" in ""|*[!0-9]*) ttl=15 ;; esac
  [ "$ttl" -gt 0 ] || return 1
  ts=$(cat "$st/reconcile/$1.ts" 2>/dev/null)
  case "$ts" in ""|*[!0-9]*) return 1 ;; esac
  [ $(( $(date +%s) - 10#$ts )) -lt "$ttl" ]
}
_lease_reconcile_mark() {
  local st dir f tf
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  dir="$st/reconcile"
  mkdir -p "$dir" 2>/dev/null || return 0
  f="$dir/$1.ts"; tf=$(mktemp "$f.XXXXXX" 2>/dev/null) || return 0
  if printf '%s\n' "$(date +%s)" > "$tf" && mv -f "$tf" "$f"; then :; else rm -f "$tf"; fi
}
_LEASE_JSON_DUP_PY='
import json, sys
def no_dup(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(k)
        out[k] = v
    return out
json.loads(sys.stdin.read(), object_pairs_hook=no_dup)
'
_lease_reconcile_parse_live() { # <json> → 首行 __OK__ + 每行存活 id；原始文本层先拒重复对象键，再由 jq 校验单文档与白名单（缓解 vm_list 忽略 curl rc 后 200 截断体，instabox-api.sh 不改）
  printf '%s' "$1" | python3 -I -B -c "$_LEASE_JSON_DUP_PY" >/dev/null 2>&1 || return 1
  printf '%s' "$1" | jq -s -r '
    def okm: (type=="object") and ((.id|type)=="string") and (.id|test("^m_[A-Za-z0-9_-]+\\z"));
    def uniq: ([.[].id] | length == (unique | length));
    if length != 1 then error("ndoc") else .[0] end |
    if type=="array" then if ([.[]|okm]|all) and uniq then [.[]|select((.state//"")!="deleted")|.id] else error("bad") end
    elif type=="object" then
      if (.machines|type)!="array" then error("bad")
      elif (.machines|length) as $n | [to_entries[] | select(.key != "machines") | (((.key == "nextCursor" and .value == null) or ((.key == "total" or .key == "totalCount" or .key == "total_count") and (.value|type)=="number" and .value==$n)) | not)] | any then error("key")
      elif (([.machines[]|okm]|all) and (.machines|uniq))|not then error("bad")
      else [.machines[]|select((.state//"")!="deleted")|.id] end
    else error("bad") end | (["__OK__"] + .) | .[]' 2>/dev/null
}
_lease_reconcile_old() { # <路径> [now] → rc 0 记录 mtime 达到最小对账年龄（默认 120s、下限 30s，防最终一致性误删）
  local p="$1" now="${2:-$(date +%s)}" min="${VM_FREE_RECONCILE_MIN_AGE:-120}" mt
  case "$min" in ""|*[!0-9]*) min=120 ;; *) min=$((10#$min)); [ "$min" -ge 30 ] || min=30 ;; esac
  [ -f "$p" ] && [ ! -L "$p" ] && mt=$(stat -c %Y "$p" 2>/dev/null || stat -f %m "$p" 2>/dev/null) || return 1
  case "$mt" in ""|*[!0-9]*) return 1 ;; esac; [ $((now - 10#$mt)) -ge "$min" ]
}
_lease_reconcile_acct() { # <acct> <state_dir> → 不持全局锁发 GET，锁内复核后仅释陈旧 machines/m_*
  local acct="$1" st="$2" rld fld inflight snaps="" d mid sig lrc ra parsed prc live="|" line cur now lc
  [ -n "$st" ] || return 2
  _lease_lock "free-reconcile.${acct}" || return 1; rld="$_LEASE_LOCK_FD"
  if lease_cooling "$acct" || _lease_reconcile_fresh "$acct"; then _lease_unlock "$rld"; return 1; fi
  _lease_lock "free-stagger" || { _lease_unlock "$rld"; return 1; }; fld="$_LEASE_LOCK_FD"
  lc=$(_lease_free_live_count) || { _lease_unlock "$fld"; _lease_unlock "$rld"; return 2; }
  if [ "$lc" -lt "$(_lease_free_cap)" ]; then _lease_unlock "$fld"; _lease_unlock "$rld"; return 0; fi
  inflight=$(_lease_free_inflight_mids "$st"); now=$(date +%s)
  for d in "$st/machines"/m_*; do
    [ -f "$d" ] && [ ! -L "$d" ] && _lease_reconcile_old "$d" "$now" || continue; mid=$(basename "$d")
    case "$inflight" in *"|${mid}|"*) continue ;; esac
    [ "$(sed -n '1p' "$d" 2>/dev/null)" = "$acct" ] && sig=$(_lease_file_sig "$d") && snaps="${snaps}${mid}	${sig}"$'\n'
  done
  _lease_unlock "$fld"
  if [ -z "$snaps" ]; then _lease_unlock "$rld"; return 1; fi
  VM_HTTP_TIMEOUT="${VM_HTTP_TIMEOUT:-15}" vm_list "$acct"; lrc=$?
  if [ "${VM_CODE:-}" = 429 ]; then
    ra="${VM_RETRY_AFTER:-30}"; case "$ra" in ""|*[!0-9]*|0) ra=30 ;; esac
    lease_cooldown_set "$acct" "$ra" || true; _lease_unlock "$rld"; return 1
  fi
  _lease_reconcile_mark "$acct"
  if [ "$lrc" != 0 ] || [ "${VM_CODE:-}" != 200 ]; then _lease_unlock "$rld"; return 1; fi
  parsed=$(_lease_reconcile_parse_live "$VM_BODY"); prc=$?
  if [ "$prc" != 0 ] || [ "$(printf '%s\n' "$parsed" | sed -n '1p')" != "__OK__" ]; then _lease_unlock "$rld"; return 1; fi
  while IFS= read -r line; do [ -n "$line" ] && [ "$line" != "__OK__" ] && live="${live}${line}|"; done <<EOF
$parsed
EOF
  _lease_lock "free-stagger" || { _lease_unlock "$rld"; return 1; }; fld="$_LEASE_LOCK_FD"
  inflight=$(_lease_free_inflight_mids "$st"); now=$(date +%s)
  while IFS='	' read -r mid sig; do
    [ -n "$mid" ] || continue
    case "$live" in *"|${mid}|"*) continue ;; esac
    case "$inflight" in *"|${mid}|"*) continue ;; esac
    cur=$(_lease_file_sig "$st/machines/$mid") && [ "$cur" = "$sig" ] && _lease_reconcile_old "$st/machines/$mid" "$now" && rm -f "$st/machines/$mid" 2>/dev/null || true
  done <<EOF
$snaps
EOF
  _lease_unlock "$fld"; _lease_unlock "$rld"
  lc=$(_lease_free_live_count) || return 2
  [ "$lc" -lt "$(_lease_free_cap)" ]
}
lease_free_reconcile_live() { # [repo_dir] → 满额且存在陈旧候选时按账户合并对账；rc 0 = 已有空位
  local repo="${1:-${PROVIDER_REPO:-}}" st fld inflight d mid a accts="" seen="|" now lc
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  _lease_lock "free-stagger" || return 1; fld="$_LEASE_LOCK_FD"
  lc=$(_lease_free_live_count) || { _lease_unlock "$fld"; return 2; }
  if [ "$lc" -lt "$(_lease_free_cap)" ]; then _lease_unlock "$fld"; return 0; fi
  inflight=$(_lease_free_inflight_mids "$st"); now=$(date +%s)
  for d in "$st/machines"/m_*; do
    [ -f "$d" ] && [ ! -L "$d" ] && _lease_reconcile_old "$d" "$now" || continue; mid=$(basename "$d")
    case "$inflight" in *"|${mid}|"*) continue ;; esac
    a=$(sed -n '1p' "$d" 2>/dev/null)
    vm_acct_ok "$a" && _lease_is_free "$a" || continue; lease_cooling "$a" && continue
    case "$seen" in *"|${a}|"*) continue ;; esac; seen="${seen}${a}|"; accts="$accts $a"
  done
  _lease_unlock "$fld"
  accts="${accts# }"; [ -n "$accts" ] || return 1
  vm_repo_guard "$repo" >/dev/null 2>&1 || return 1
  for a in $accts; do _lease_reconcile_acct "$a" "$st" && return 0; done
  lc=$(_lease_free_live_count) || return 2
  [ "$lc" -lt "$(_lease_free_cap)" ]
}
_lease_free_stagger_gap() {
  local smin="${VM_FREE_STAGGER_SECS:-${VM_FREE_STAGGER_MIN:-30}}" smax="${VM_FREE_STAGGER_SECS:-${VM_FREE_STAGGER_MAX:-60}}" span
  case "$smin" in ""|*[!0-9]*) smin=30 ;; esac; case "$smax" in ""|*[!0-9]*) smax=60 ;; esac
  [ "$smax" -ge "$smin" ] || smax="$smin"; span=$((smax - smin + 1))
  if [ "$span" -gt 1 ]; then printf '%s' $((smin + (RANDOM % span))); else printf '%s' "$smin"; fi
}
lease_free_quarantine() {
  local acct="${1:-}" secs="${2:-${VM_FREE_QUARANTINE_SECS:-3600}}" st qf tf
  _lease_is_free "$acct" || return 0
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  lease_cooldown_set "$acct" "$secs" || return 2
  case "$secs" in ""|*[!0-9]*) secs=3600 ;; esac
  qf="$st/quarantine/$acct"; mkdir -p "$(dirname "$qf")" 2>/dev/null || return 2
  tf=$(mktemp "$qf.XXXXXX" 2>/dev/null) || return 2
  if printf '%s\n' "$(( $(date +%s) + secs ))" > "$tf"; then mv -f "$tf" "$qf"; else rm -f "$tf"; return 2; fi
}
lease_free_after_delete() { _lease_is_free "${1:-}" || return 0; lease_cooldown_set "$1" "${VM_FREE_COOLDOWN_SECS:-600}"; }

# 回收可安全回收的残骸（规则见文件头）。调用方须持账户锁；rename 成功者才清理，rc 0 = 已回收
_lease_reclaim() { # <槽位目录>
  local d="$1" pid sent rd
  [ -d "$d" ] || return 1
  if [ ! -f "$d/pid" ]; then
    # mkdir 后字段还没写完：超过 1 分钟视为残骸
    [ -n "$(find "$d" -maxdepth 0 -mmin +1 2>/dev/null)" ] || return 1
  else
    pid=$(cat "$d/pid" 2>/dev/null); sent=$(cat "$d/sent" 2>/dev/null)
    _lease_pid_dead "$pid" && [ "$sent" = 0 ] || return 1
  fi
  rd="$d.reap.$$.$RANDOM$RANDOM"
  mv "$d" "$rd" 2>/dev/null || return 1
  rm -rf "$rd"
  return 0
}

_lease_try_account_locked() { # <账户> <命令名> <上限>
  local acct="$1" cmd="$2" cap="$3" lroot root i d n
  lroot=$(lease_root) && [ -n "$lroot" ] || return 2
  root="$lroot/$acct"
  mkdir -p "$root" || return 2
  # 先遍历全部已有槽位（含编号超过当前 cap 的）回收残骸，再数有效占用；cap 只限制新槽位的编号范围
  n=0
  for d in "$root"/*.d; do
    [ -d "$d" ] || continue
    _lease_reclaim "$d" || n=$((n + 1))
  done
  i=1
  while [ "$i" -le "$cap" ] && [ "$n" -lt "$cap" ]; do
    d="$root/$i.d"
    if mkdir "$d" 2>/dev/null; then
      LEASE_ACCOUNT="$acct"; LEASE_SLOT="$i"; LEASE_DIR="$d"
      _lease_selfpid
      LEASE_OWNER=$(_lease_token "$_LEASE_SELF_PID")
      lease_set owner "$LEASE_OWNER"
      lease_set account "$acct"; lease_set slot "$i"; lease_set cmd "$cmd"
      lease_set started "$(date +%s)"; lease_set state reserved; lease_set sent 0
      lease_set pid "$_LEASE_SELF_PID"
      return 0
    fi
    i=$((i + 1))
  done
  return 1
}

lease_try_account() { # <账户> <命令名> → rc 0 并设置 LEASE_*
  local acct="$1" cmd="$2" cap ld rc lrc
  cap=$(lease_effective_cap "$acct") || return 2
  [ "$cap" -gt 0 ] || return 1
  _lease_lock "$acct"; lrc=$?
  [ "$lrc" = 0 ] || return "$lrc"
  ld="$_LEASE_LOCK_FD"
  _lease_try_account_locked "$acct" "$cmd" "$cap"; rc=$?
  _lease_unlock "$ld"
  return "$rc"
}

# lease_acquire [命令名] [最长等待秒数]：按账户顺序找有空位且不在冷却的账户；都不行就轮询排队，超时 rc 3
lease_acquire() {
  local cmd="${1:-run}" wait="${2:-0}" deadline acct accts lc
  vm_state_dir >/dev/null || return 2
  vm_shared_path >/dev/null || return 2
  cmd=$(printf '%s' "$cmd" | LC_ALL=C tr -c 'A-Za-z0-9_.:-' '_' | cut -c1-40)
  case "$wait" in ""|*[!0-9]*) wait=0 ;; esac
  deadline=$(( $(date +%s) + wait ))
  while :; do
    accts=$(lease_accounts) || return 2
    for acct in $accts; do
      vm_acct_ok "$acct" || continue
      lease_cooling "$acct" && continue
      if _lease_is_free "$acct"; then
        lc=$(_lease_free_live_count) || return 2
        [ "$lc" -ge "$(_lease_free_cap)" ] && continue
      fi
      lease_try_account "$acct" "$cmd" && return 0
    done
    [ "$(date +%s)" -lt "$deadline" ] || return 3
    sleep "${VM_LEASE_POLL:-1}"
  done
}

# 单次创建用的临时租约目录（VM 写者用）：放在 creating/ 下而不是 leases/ 下，不计入任何账户的槽位、不会被别的进程当作占用，也不留残骸占槽；
# 只为复用 lease_vm_create 的幂等键 / 操作轮询 / 失败善后。创建结束后调用方一律 lease_release 丢弃。
lease_open_adhoc() { # <账户> <命令名> → rc 0 并设置 LEASE_*
  local acct="$1" cmd="$2" st d
  vm_acct_ok "$acct" || return 2
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  mkdir -p "$st/creating" || return 2
  d=$(mktemp -d "$st/creating/c.XXXXXX") || return 2
  LEASE_ACCOUNT="$acct"; LEASE_SLOT=""; LEASE_DIR="$d"
  _lease_selfpid
  LEASE_OWNER=$(_lease_token "$_LEASE_SELF_PID")
  lease_set owner "$LEASE_OWNER" || return 2
  lease_set account "$acct"; lease_set cmd "$cmd"
  lease_set started "$(date +%s)"; lease_set state reserved; lease_set sent 0
  lease_set pid "$_LEASE_SELF_PID"
  return 0
}

# 释放：核对 owner，rename 走再清理；槽位若已不属于本进程（被回收后重建）则只清本地变量，不动别人的租约
lease_release() {
  local rd lroot st
  if lroot=$(lease_root) && [ -n "$lroot" ] && st=$(vm_state_dir) && [ -n "$st" ]; then
    case "$LEASE_DIR" in
      "$lroot"/*.d|"$st/creating"/c.*)
        if _lease_owned; then
          rd="$LEASE_DIR.reap.$$.$RANDOM$RANDOM"
          mv "$LEASE_DIR" "$rd" 2>/dev/null && rm -rf "$rd"
        fi ;;
    esac
  fi
  LEASE_ACCOUNT=""; LEASE_SLOT=""; LEASE_DIR=""; LEASE_OWNER=""
}

# 创建失败（操作 failed）后的善后：按 machineId 删机器，删净才释放租约并返回 4；删不净保留租约返回 5。
# 善后另起一整段时限（lease_vm_delete 重新武装），不与建机共用。
_lease_create_cleanup() {
  lease_vm_delete && return 4
  lease_set state failed   # 删除途中会写 deleting；退回 failed，重试时直接接着善后而不重发创建
  return 5
}

# 在已持有的租约上创建机器。Idempotency-Key 与机器名落盘在租约里：同一次尝试（含进程重启后的重试）复用同一个。
# lease_vm_create [仓路径]：给了仓路径就对它重新做出机判定（vm_repo_guard）；没给就复核 vm_repo_guard 记下的仓。
lease_vm_create() {
  local idem iid name body rc was_sent st resp opid mid ostate
  [ -d "$LEASE_DIR" ] || return 2
  _lease_owned || return 2
  if [ -n "${1:-}" ]; then vm_repo_guard "$1" || return 2; fi
  # 上次创建操作已判 failed 而善后没删净：直接接着善后，不再重发创建
  [ "$(lease_get state)" = failed ] && { _lease_create_cleanup; return $?; }
  # 幂等键、机器名、sent 标记都必须先落盘成功才允许发 POST；落盘失败 = 确认未发送
  idem=$(lease_get idem)
  if [ -z "$idem" ]; then
    idem=$(vm_uuid)
    lease_set idem "$idem" || { echo "lease: 幂等键落盘失败，未发送创建请求" >&2; return 2; }
  fi
  iid=$(vm_install_id) && [ -n "$iid" ] || { echo "lease: install_id 读取失败，未发送创建请求" >&2; return 2; }
  name=$(lease_get vmname)
  if [ -z "$name" ]; then
    if _lease_is_free "$LEASE_ACCOUNT"; then name="dev-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')" || return 2
    else name="wfvt-${iid}-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')" || return 2; fi
    lease_set vmname "$name" || { echo "lease: 机器名落盘失败，未发送创建请求" >&2; return 2; }
  fi
  # 请求体字段出处：instabox 文档 https://instabox.sh/docs/machines.md 的 "Create parameters"（快照 tests/fixtures/instabox/llms-2026-11.txt 约 426-453 行）：
  #   templateId 与 snapshotId 是两种不同的资源（模板 / 用户快照，二选一，快照可用 ID 或名称）；vcpus + memMiB 成对；maxRunMinutes（运行满即暂停）；
  #   deleteAfterSeconds（60..86400，服务端到点删除，孤儿机器的兜底）；metadata（键 [A-Za-z0-9_.-]，值 512 字符内）；
  #   vault:false + secrets:[] 恒带（https://instabox.sh/docs/secrets.md：新机器不接收任何 Vault / Org Secrets 凭据；模型凭据是 VM 专用 gateway key，由 vmrun 经 exec --stdin 写进 VM 内 models.json，不走 Secrets）。
  # 调用方用环境变量传入：VM_TEMPLATE | VM_SNAPSHOT（二选一，都缺则 agent-browser 模板）、VM_VCPUS VM_MEMMIB VM_MAXRUN VM_DELETE_AFTER、VM_META_TASK VM_META_EXEC VM_META_CALL。
  # metadata 里的 wfvt_install 供 vm-reap 按标签判归属；机器名前缀同样可判。
  body=$(jq -nc --arg n "$name" --arg t "${VM_TEMPLATE:-}" --arg s "${VM_SNAPSHOT:-}" --arg i "$iid" \
    --arg vc "${VM_VCPUS:-}" --arg mm "${VM_MEMMIB:-}" --arg mr "${VM_MAXRUN:-}" --arg da "${VM_DELETE_AFTER:-}" \
    --arg mt "${VM_META_TASK:-}" --arg me "${VM_META_EXEC:-}" --arg mc "${VM_META_CALL:-}" '
    ({name:$n, metadata:({wfvt_install:$i} + (if $mt=="" then {} else {legion_task:$mt} end) + (if $mc=="" then {} else {legion_call:$mc} end) + (if $me=="" then {} else {legion_exec:$me} end))}
      + (if $s != "" then {snapshotId:$s} else {templateId:(if $t=="" then "agent-browser" else $t end)} end)
      + (if ($vc|test("^[0-9]+\\z")) and ($mm|test("^[0-9]+\\z")) then {vcpus:($vc|tonumber), memMiB:($mm|tonumber)} else {} end)
      + (if ($mr|test("^[0-9]+\\z")) then {maxRunMinutes:($mr|tonumber)} else {} end)
      + (if ($da|test("^[0-9]+\\z")) then {deleteAfterSeconds:($da|tonumber)} else {} end)
      + {vault:false, secrets:[]})') || return 2
  # 本地预检先行：仓策略、基址、key 任一不过都是「确认未发送」，租约保持原样，绝不写 sent=1
  vm_preflight "$LEASE_ACCOUNT" || return 2
  was_sent=$(lease_get sent)
  if _lease_is_free "$LEASE_ACCOUNT" && [ "$was_sent" != 1 ]; then
    local fld lrc tsf last gap now elapsed tf stagger_now st_dir lc
    lease_cooling "$LEASE_ACCOUNT" && { lease_release; return 3; }
    _lease_lock "free-stagger"; lrc=$?
    [ "$lrc" = 0 ] || { [ "$lrc" = 2 ] && return 2; lease_release; return 3; }
    fld="$_LEASE_LOCK_FD"
    lc=$(_lease_free_live_count) || { _lease_unlock "$fld"; return 2; }
    if lease_cooling "$LEASE_ACCOUNT" || [ "$lc" -ge "$(_lease_free_cap)" ]; then
      _lease_unlock "$fld"; lease_release; return 3
    fi
    st_dir=$(vm_state_dir) && [ -n "$st_dir" ] || { _lease_unlock "$fld"; return 2; }
    tsf="$st_dir/locks/free-stagger.ts"
    if [ -L "$tsf" ] || [ -d "$tsf" ]; then
      _lease_unlock "$fld"
      echo "lease: stagger 时间戳路径非法，拒绝免费档建机: $tsf" >&2; return 2
    fi
    last=""
    if [ -e "$tsf" ]; then
      if [ ! -f "$tsf" ] || [ ! -r "$tsf" ] || [ ! -w "$tsf" ]; then
        _lease_unlock "$fld"
        echo "lease: stagger 时间戳不可读写，拒绝免费档建机: $tsf" >&2; return 2
      fi
      last=$(cat "$tsf" 2>/dev/null) || {
        _lease_unlock "$fld"
        echo "lease: stagger 时间戳读取失败，拒绝免费档建机: $tsf" >&2; return 2
      }
      case "$last" in
        ""|*[!0-9]*)
          _lease_unlock "$fld"
          echo "lease: stagger 时间戳损坏，拒绝免费档建机: $tsf" >&2; return 2 ;;
      esac
    fi
    gap=$(_lease_free_stagger_gap)
    if [ -n "$last" ] && [ "$gap" -gt 0 ]; then
      now=$(date +%s); elapsed=$((now - last)); [ "$elapsed" -ge 0 ] || elapsed=0
      if [ "$elapsed" -eq 0 ]; then sleep "$gap"; elif [ "$elapsed" -le "$gap" ]; then sleep "$((gap - elapsed + 1))"; fi
    fi
    stagger_now=$(date +%s)
    tf=$(mktemp "${tsf}.XXXXXX" 2>/dev/null) || {
      _lease_unlock "$fld"
      echo "lease: stagger 时间戳临时文件创建失败，拒绝免费档建机" >&2; return 2
    }
    if ! printf '%s\n' "$stagger_now" > "$tf" 2>/dev/null || ! mv -f "$tf" "$tsf" 2>/dev/null; then
      rm -f "$tf" 2>/dev/null || true
      _lease_unlock "$fld"
      echo "lease: stagger 时间戳落盘失败，拒绝免费档建机" >&2; return 2
    fi
    if [ "$(cat "$tsf" 2>/dev/null)" != "$stagger_now" ]; then
      _lease_unlock "$fld"
      echo "lease: stagger 时间戳落盘校验失败，拒绝免费档建机" >&2; return 2
    fi
    if ! lease_set state unknown || ! lease_set sent 1; then
      lease_set state reserved 2>/dev/null || true; _lease_unlock "$fld"
      echo "lease: sent 标记落盘失败，未发送创建请求" >&2; return 2
    fi
    _lease_unlock "$fld"
  elif [ "$was_sent" != 1 ]; then
    if ! lease_set state unknown; then echo "lease: 状态落盘失败，未发送创建请求" >&2; return 2; fi
    if ! lease_set sent 1; then
      lease_set state reserved
      echo "lease: sent 标记落盘失败，未发送创建请求" >&2; return 2
    fi
  fi
  vm_mutate "$LEASE_ACCOUNT" POST /machines "$body" "$idem"; rc=$?
  if [ "$rc" = 2 ]; then
    # 本次一个请求都没交给 curl（预检之后才出现的本地问题）：只有首次尝试才退回未发送状态
    if [ "$was_sent" != 1 ] && [ "${VM_SENT:-0}" != 1 ]; then lease_set sent 0; lease_set state reserved; fi
    return 2
  fi
  case "$VM_CODE" in
    2??)
      # 202 操作对象：顶层 id 是操作 ID，machineId 才是机器 ID，state 初始为 queued
      resp="$VM_BODY"
      opid=$(printf '%s' "$resp" | jq -r '.id // empty' 2>/dev/null)
      mid=$(printf '%s' "$resp" | jq -r '.machineId // empty' 2>/dev/null)
      ostate=$(printf '%s' "$resp" | jq -r '.state // empty' 2>/dev/null)
      case "$opid" in op_*) ;; *) return 5 ;; esac
      case "$opid" in *[!A-Za-z0-9_-]*) return 5 ;; esac
      case "$mid" in m_*) ;; *) return 5 ;; esac
      case "$mid" in *[!A-Za-z0-9_-]*) return 5 ;; esac
      # 机器 ID 落盘失败：机器已存在但删不掉，不能报成功；保持 sent=1 的未知状态，留给对账
      if ! lease_set vm_id "$mid"; then
        echo "lease: 机器 ${mid} 已创建但 vm_id 落盘失败，租约保留待对账" >&2; return 5
      fi
      _lease_machine_write "$mid" "$LEASE_ACCOUNT" "${VM_DELETE_AFTER:-5400}" 2>/dev/null || true
      lease_set op_id "$opid" || echo "lease: op_id 落盘失败（vm_id 已保存）" >&2
      lease_set state creating || { echo "lease: 状态落盘失败，租约保留" >&2; return 5; }
      vm_wait_op "$LEASE_ACCOUNT" "$opid" "$ostate" "$mid"
      case "$VM_OP_STATE" in
        succeeded)
          lease_set state active || { echo "lease: active 状态落盘失败，租约保留" >&2; return 5; }
          return 0 ;;
        failed) lease_set state failed; _lease_create_cleanup; return $? ;;
        *) return 5 ;;   # 仍在 queued/running 或轮询出错：结果未知，租约保留
      esac ;;
    400|401|403|404|422|429)
      case "$VM_CODE" in 401|403|429) lease_free_quarantine "$LEASE_ACCOUNT" || true ;; esac
      # 先前请求（上一次调用，或本次内部重试里的网络错误/5xx）结果不确定时，这次拒绝只证明本次请求没生效，
      # 不能证明机器不存在：保留租约与对账信息，返回结果未知
      if [ "$was_sent" = 1 ] || [ "${VM_AMBIG:-0}" = 1 ]; then return 5; fi
      # 首次尝试即收到 429（此前没有任何发送、也没有不确定请求）：额度类拒绝，返回 3 与「槽位已满或额度用尽」同类（冷却已由 vm_mutate 记下）；已发送之后的 429 仍走上面的 5
      if [ "$VM_CODE" = 429 ]; then lease_release; return 3; fi
      lease_release; return 4 ;;   # 整个尝试都确认被拒（其余拒绝码）
    *) return 5 ;;   # 408、409、其余 4xx、5xx 或无响应：结果未知，槽位保留
  esac
}

# 删机器并释放槽位。DELETE 带 Idempotency-Key 与 X-Confirm-Delete；返回 202 操作对象，
# 只有操作 succeeded、或 404（机器 ID 已确认是 m_ 开头）才释放；失败与未知保留租约并返回 5。
# 409 operation_conflict：等正在进行的操作结束，再用新的幂等键重试删除一次。
_lease_finish_delete() { # <机器> <是否允许冲突等待 0|1> → vm_apply_delete 的返回码；成功则释放租约
  local id="$1" drc st_dir
  vm_apply_delete "$LEASE_ACCOUNT" "$id" "$2"; drc=$?
  case "$drc" in
    0)
      if st_dir=$(vm_state_dir) && [ -n "$st_dir" ]; then
        rm -f "$st_dir/machines/${id}"
      fi
      lease_free_after_delete "$LEASE_ACCOUNT" || true
      lease_release; return 0 ;;
    2) return 2 ;;
    9) return 9 ;;
    *)
      if [ "${VM_DELETE_RETRY:-0}" = 1 ]; then
        # 文档（no_capacity 一节）：失败的操作对同一个 Idempotency-Key 会原样重放，重试须换新 key
        rm -f "$LEASE_DIR/del_idem"
      fi
      return 5 ;;
  esac
}
# 删机整条链路从这里重新起算一个截止时间，不继承建机剩余，也不让后面每一段各算满额。
# 返回前解除武装：删机操作成功之后如果调用方还有请求，不会被已经耗尽的截止时间卡住。
lease_vm_delete() {
  local rc=0
  _LEASE_DELETE_ARMED=0
  _lease_vm_delete_body "$@"; rc=$?
  if [ "${_LEASE_DELETE_ARMED:-0}" = 1 ]; then _vm_deadline_disarm; fi
  _LEASE_DELETE_ARMED=0
  return "$rc"
}
_lease_vm_delete_body() {
  local id didem rc drc
  [ -d "$LEASE_DIR" ] || return 2
  _lease_owned || return 2
  _vm_deadline_arm
  _LEASE_DELETE_ARMED=1
  id=$(lease_get vm_id)
  if [ -z "$id" ]; then
    # 没有机器 ID：请求从没发过才能直接释放；发过但没拿到 ID，机器可能存在，留给 vm-reap 对账
    if [ "$(lease_get sent)" = 1 ]; then return 5; fi
    lease_release; return 0
  fi
  # 机器 ID 必须是 m_ 开头：绝不把操作 ID 当机器 ID 去删（其 404 会被误当成已删除）
  case "$id" in m_*) ;; *) return 2 ;; esac
  case "$id" in *[!A-Za-z0-9_-]*) return 2 ;; esac
  didem=$(lease_get del_idem); [ -n "$didem" ] || { didem=$(vm_uuid); lease_set del_idem "$didem"; }
  vm_mutate "$LEASE_ACCOUNT" DELETE "/machines/${id}" "" "$didem" "$id"; rc=$?
  [ "$rc" = 2 ] && return 2
  _lease_finish_delete "$id" 1; drc=$?
  if [ "$drc" = 9 ]; then
    didem=$(vm_uuid)
    lease_set del_idem "$didem" || return 5
    vm_mutate "$LEASE_ACCOUNT" DELETE "/machines/${id}" "" "$didem" "$id"; rc=$?
    [ "$rc" = 2 ] && return 2
    _lease_finish_delete "$id" 0; drc=$?
  fi
  return "$drc"
}

# 供 /api/state 的 vm.leases[]：账户脱敏（只留首字符），含 vm_id、开始时间、命令名
lease_list_json() {
  local root d acct out="" line
  root=$(lease_root) && [ -n "$root" ] || return 2
  for d in "$root"/*/*.d; do
    [ -d "$d" ] || continue
    acct=$(lease_get account "$d")
    line=$(jq -nc --arg a "${acct:0:1}***" --arg v "$(lease_get vm_id "$d")" --arg s "$(lease_get started "$d")" \
      --arg c "$(lease_get cmd "$d")" --arg st "$(lease_get state "$d")" \
      '{account:$a, vm_id:(if $v=="" then null else $v end), started:(if $s=="" then null else ($s|tonumber? // null) end), cmd:$c, state:$st}')
    out="${out}${line}"$'\n'
  done
  printf '%s' "$out" | jq -s '.'
}

lease_delete_machine() { # <mid> [acct]：单机清理路径
  local mid="${1:-}" acct="${2:-}" st rec rc
  case "$mid" in m_?*) ;; *) return 2 ;; esac
  case "$mid" in *[!A-Za-z0-9_-]*) return 2 ;; esac
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  rec="$st/machines/${mid}"
  [ -n "$acct" ] || [ ! -f "$rec" ] || acct=$(sed -n '1p' "$rec" 2>/dev/null)
  vm_acct_ok "$acct" || return 2
  vm_cleanup_guard
  lease_open_adhoc "$acct" "cleanup" || return 2
  lease_set vm_id "$mid" || { lease_release; return 2; }
  lease_vm_delete; rc=$?
  lease_release
  return "$rc"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -u
  case "${1:-}" in
    list)
      vm_state_dir >/dev/null || exit $?
      lease_list_json || exit $? ;;
    cap)
      vm_state_dir >/dev/null || exit $?
      vm_shared_path >/dev/null || exit $?
      lease_effective_cap "${2:-}" || exit $? ;;
    delete)
      vm_state_dir >/dev/null || exit $?
      lease_delete_machine "${2:-}" "${3:-}" || exit $? ;;
    *) echo "用法: lease.sh list|cap <账户>|delete <机器> [账户]" >&2; exit 2 ;;
  esac
fi
