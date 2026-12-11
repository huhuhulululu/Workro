#!/usr/bin/env bash
# instabox-api.sh: instabox HTTP API 的唯一调用层（可 source，也可直接执行）。bash 3.2 / BSD 工具兼容。
#
# 接口形状依据：tests/fixtures/instabox/llms-2026-11.txt（P0 第 1 步收录的官方文档快照）
#   "API keys and SDK / 3. HTTP"：key 走 X-API-Key；生命周期调用需 Idempotency-Key（缺则 400），重试同一请求须复用同一个；
#       POST /v1/machines 创建，GET /v1/operations/{id}?wait=25s 长轮询到 succeeded/failed，
#       DELETE /v1/machines/{id} 须带 X-Confirm-Delete: <id>。
#   "Changes run as operations"（api.md 概述，约 3056 行）：创建、启停、删除一律 202 Accepted 并返回 operation 对象。
#   "Machines / Create a machine"（约 3193 行）：202 响应 {id: "op_...", machineId: "m_...", type, state: queued, error}；
#       顶层 id 是操作 ID，机器 ID 在 machineId，二者不可混用。
#   "Machines / Delete a machine"（约 3326 行）：同样 202 操作对象；X-Confirm-Delete 须等于机器 ID。
#   "Operations / Get an operation"（约 3953 行）：GET /v1/operations/{id}?wait=25s（wait 最多 30s），state 为
#       queued -> running -> succeeded | failed；failed 时 error 含 code/message。
#   "SDK reference / Errors"：429 为 quota_exceeded / rate_limited；502/503/504 与网络错误可带同一 Idempotency-Key 重试。
#   "Machines / Labels"：创建时可带 metadata 标签；"Create parameters"：templateId。
# 文档快照里没有的、由任务书给定的假设（真机核对前以 mock 为准）：
#   429 响应体含 retryAfterSeconds（缺则退回 Retry-After 响应头，再缺按 30 秒）；列表响应为 {"machines":[...]} 或裸数组。
#
# 不变量：
#   - key 不进 argv：每次请求 `printf 配置 | env -i PATH=/usr/bin:/bin <绝对路径 curl> -q -K -`，key 只在 curl 配置（stdin）里出现。
#   - key 不进 xtrace：vm_call 与 vm_key_read 内部关闭 xtrace，返回前恢复。
#   - 不准出机的仓（local_only 或不在上云清单）一律 rc 2、零外部请求：先调 vm_repo_guard（scripts/legion/policy.sh 的 repo_egress_verdict），
#     之后每次 vm_call 都对 guard 记下的仓路径用同一判定重新判定（不是进程级闩锁）。
#   - API 基址写死 https://api.instabox.sh/v1；只有测试模式（VM_TEST_API 非空）才可覆盖，且测试模式下只许严格形如
#     http://127.0.0.1:端口[/路径] 或 http://localhost:端口[/路径]（拒绝 userinfo、换行、引号），
#     并禁止读真实 key（只读 VM_TEST_KEY_DIR 下的文件，或 VM_TEST_SECURITY_BIN 指向的桩）。
#   - 非测试模式须设置 WORKRO_VM_STATE_BASE（绝对路径、不含 ..）；VM_STATE / VM_SHARED / CONSOLE_STATE / VM_TIERS
#     仅接受落在该目录之下的覆盖值，未设 WORKRO_VM_STATE_BASE 时失败关闭。
#   - key 位置由运维环境变量与账户 id 拼接，不内置默认路径或服务名：
#     Keychain 服务名前缀由 WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX 提供（拼接为 <prefix>.<id>），
#     文件目录由 WORKRO_INSTABOX_KEY_DIR 提供（拼接为 <dir>/<id>，目录 700、文件 600、非 symlink、属主本人、读前读后 inode 不变）；
#     对应变量未设时一律失败关闭。
#   - 读到的 key 只允许 [A-Za-z0-9_.-]，防止夹带 curl 配置语句（curl -K 读的是配置文件格式）；写进 curl 配置的其他字段
#     （URL、体、临时路径、超时）同样拒绝换行与未转义引号。
# 退出码约定：0 成功 / 2 配置、key、策略不合法（确认未发请求）/ 6 无 HTTP 响应（网络错误）。
# VM_CODE 保存最近一次 HTTP 状态码；VM_SENT=1 表示本次 vm_mutate 里至少有一次请求真正交给了 curl。
#
# 操作等待（vm_wait_op；建机与删机由 providers/instabox.sh 套上总时限）：
#   VM_OP_DEADLINE      等待操作完成的总时限（秒）。provider 入口未设置时缺省 600。
#                       口径：只约束「等待操作完成」这一段。vm_wait_op 进入时生效，离开时解除对普通请求的收紧
#                       （预算原点按设计保留，供同一次删机链路的下一次等待继续用剩余时间）。
#                       长轮询的客户端超时不超过剩余时间加余量（2 秒）。普通请求（含建后核对、DELETE / POST 本身）
#                       用 VM_HTTP_TIMEOUT，不受截止时间影响。
#                       删机整条链路（第一次删除、409、等冲突操作、第二次删除、等删除操作）共用这一个截止时间。
#                       建机与其失败后的善后各有一段时限：善后（lease_vm_delete）重新武装一整段，不与建机共用，
#                       以免建机把时限耗尽后删不掉机器。建机成功返回后、建后核对之前解除武装。
#                       计时用 bash 的 SECONDS，不受系统时间调整影响。
#   VM_OP_WAIT          单次长轮询让服务端等待的秒数，缺省 25，最大 999。每一轮实际带的等待不超过剩余时间。
#   VM_OP_RETRIES       轮询连续失败上限，缺省 5。网络错误、5xx、429 都计入，并计入总时限。
#                       429 按响应里的 retryAfterSeconds 退避（没有则用 VM_BACKOFF），不再立即放弃。
#   VM_OP_MIN_INTERVAL  非终态轮询的最小间隔（秒），缺省 2。服务端这一轮已经长轮询等满时不再额外睡。
#   VM_OP_POLLS         只在未设置 VM_OP_DEADLINE 时生效，缺省 3。这是直接调用 lease_vm_create / vm_wait_op 的兼容
#                       （不经 provider 入口，不能改成缺省再空等 600 秒）。provider 设置截止时间之后，VM_OP_POLLS 不再生效。

_VM_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VM_API_BASE_REAL="https://api.instabox.sh/v1"
_VM_REPO_CHECKED=""
_VM_REPO_PATH=""
_VM_CLEANUP=""   # 只有 vm_cleanup_guard 能设；source 时无条件清空，调用者环境里的同名变量无效
_VM_DL_ORIGIN=""
_VM_DL_BUDGET=""
_VM_DL_SCOPE=0          # 1 只在 vm_wait_op 的等待范围内；离开后普通请求不再被收紧
_VM_DL_ENTERED=0
_VM_DL_SCOPE_SAVED=0
VM_SENT=0
VM_AMBIG=0   # vm_mutate 内部出现过结果不确定的请求（网络错误或 502/503/504）

vm_test_mode() { [ -n "${VM_TEST_API:-}" ]; }

# 运行态状态根目录：非测试模式须由 WORKRO_VM_STATE_BASE 提供（绝对路径且不含 ..），未设失败关闭
_vm_state_base() {
  local b="${WORKRO_VM_STATE_BASE:-}"
  if [ -z "$b" ]; then
    echo "vm: 未设置 WORKRO_VM_STATE_BASE（VM 状态根目录），拒绝运行" >&2
    return 2
  fi
  case "$b" in
    /*) ;;
    *) echo "vm: WORKRO_VM_STATE_BASE 须为绝对路径" >&2; return 2 ;;
  esac
  case "$b" in
    *..*) echo "vm: WORKRO_VM_STATE_BASE 不得含 .." >&2; return 2 ;;
  esac
  while [ "${b%/}" != "$b" ]; do b="${b%/}"; done
  if [ -z "$b" ]; then
    echo "vm: WORKRO_VM_STATE_BASE 不能为根目录" >&2
    return 2
  fi
  printf '%s' "$b"
}

# 运行态路径覆盖：测试模式照单全收；非测试模式只认 WORKRO_VM_STATE_BASE 之下（且不含 ..）的值，否则回落默认
_vm_state_path() { # <覆盖值> <默认值>
  local v="$1" d="$2" base
  if vm_test_mode || [ -z "$v" ]; then
    [ -n "${v:-$d}" ] || return 2
    printf '%s' "${v:-$d}"
    return 0
  fi
  base=$(_vm_state_base) && [ -n "$base" ] || return 2
  case "$v" in
    *..*) [ -n "$d" ] || return 2; printf '%s' "$d" ;;
    "$base"/*) printf '%s' "$v" ;;
    *) [ -n "$d" ] || return 2; printf '%s' "$d" ;;
  esac
}
vm_state_dir() {
  local base out
  if vm_test_mode; then
    [ -n "${VM_STATE:-}" ] || { echo "vm: 测试模式须设置 VM_STATE" >&2; return 2; }
    printf '%s' "$VM_STATE"
    return 0
  fi
  base=$(_vm_state_base) && [ -n "$base" ] || return 2
  out=$(_vm_state_path "${VM_STATE:-}" "${base}/vm") && [ -n "$out" ] || return 2
  printf '%s' "$out"
}
vm_shared_path() {
  local base cdir out
  if vm_test_mode; then
    if [ -n "${VM_SHARED:-}" ]; then
      printf '%s' "$VM_SHARED"
      return 0
    fi
    [ -n "${CONSOLE_STATE:-}" ] || { echo "vm: 测试模式须设置 VM_SHARED 或 CONSOLE_STATE" >&2; return 2; }
    printf '%s/shared.json' "${CONSOLE_STATE%/}"
    return 0
  fi
  base=$(_vm_state_base) && [ -n "$base" ] || return 2
  cdir=$(_vm_state_path "${CONSOLE_STATE:-}" "${base}/console") && [ -n "$cdir" ] || return 2
  out=$(_vm_state_path "${VM_SHARED:-}" "${cdir}/shared.json") && [ -n "$out" ] || return 2
  printf '%s' "$out"
}

# 本机 install_id：8 位小写十六进制，首次生成后固定；机器名前缀 wfvt-<install_id>-（vm-reap 按它判归属）。
vm_install_id() {
  local d f id fresh re='^[0-9a-f]{8}$'
  d=$(vm_state_dir) && [ -n "$d" ] || return 2
  f="$d/install_id"
  mkdir -p "$d" 2>/dev/null || return 2
  if [ ! -s "$f" ]; then
    fresh=$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
    ( set -C; printf '%s\n' "$fresh" > "$f" ) 2>/dev/null
  fi
  id=$(cat "$f" 2>/dev/null)
  [[ "$id" =~ $re ]] || { sleep 0.2; id=$(cat "$f" 2>/dev/null); }
  [[ "$id" =~ $re ]] || { echo "vm: install_id 文件损坏: $f" >&2; return 2; }
  printf '%s' "$id"
}

vm_api_base() {
  local re='^http://(127\.0\.0\.1|localhost):([0-9]{1,5})(/[A-Za-z0-9._/-]*)?$' port
  if vm_test_mode; then
    # 整串严格匹配（$ 只在串尾；含换行、@、引号、空格的值都匹配不上），端口 1..65535
    if [[ "$VM_TEST_API" =~ $re ]]; then
      port="${BASH_REMATCH[2]}"
      if [ "$((10#$port))" -ge 1 ] && [ "$((10#$port))" -le 65535 ]; then
        printf '%s' "${VM_TEST_API%/}"; return 0
      fi
    fi
    echo "vm: VM_TEST_API 只允许 http://127.0.0.1:端口 或 http://localhost:端口" >&2
    return 2
  fi
  printf '%s' "$VM_API_BASE_REAL"
}

vm_acct_ok() { case "$1" in ""|*[!A-Za-z0-9_-]*) return 1 ;; esac; [ "${#1}" -le 32 ]; }

# 账户字段读取（只读 shared.json；写入只经控制台进程）
vm_account_field() { # <id> <字段> → 打印值；账户不存在 rc 2；key_source 缺省 keychain
  local acct="$1" f="$2" v sp
  sp=$(vm_shared_path) && [ -n "$sp" ] || return 2
  [ -f "$sp" ] || return 2
  # -e：账户不存在（select 后无输出）时 jq 非 0，整体 rc 2
  v=$(jq -er --arg id "$acct" --arg f "$f" '[.instabox.accounts[]? | select(.id==$id)][0] | select(. != null) | (if $f == "key_source" then (.key_source // "keychain") else (.[$f] // "") end) | tostring' "$sp" 2>/dev/null) || return 2
  printf '%s' "$v"
}

_vm_file_attr() { # <文件> <perm|uid|ino> ：stat 写法同 tests/lib/assert.sh:66（BSD 在前，GNU 兜底），并校验取值形状
  local f="$1" what="$2" v
  case "$what" in
    perm)
      v=$(stat -f %Lp "$f" 2>/dev/null)
      case "$v" in [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7]) ;; *) v=$(stat -c %a "$f" 2>/dev/null) ;; esac ;;
    uid)
      v=$(stat -f %u "$f" 2>/dev/null)
      case "$v" in ""|*[!0-9]*) v=$(stat -c %u "$f" 2>/dev/null) ;; esac ;;
    ino)
      v=$(stat -f %i "$f" 2>/dev/null)
      case "$v" in ""|*[!0-9]*) v=$(stat -c %i "$f" 2>/dev/null) ;; esac ;;
  esac
  printf '%s' "$v"
}

vm_key_path() { # <id> → key 文件路径（测试模式只用 VM_TEST_KEY_DIR；非测试模式须由 WORKRO_INSTABOX_KEY_DIR 提供，无默认值）
  local kd real cfg realcfg
  vm_acct_ok "$1" || return 2
  if vm_test_mode; then
    [ -n "${VM_TEST_KEY_DIR:-}" ] || return 2
    kd="${VM_TEST_KEY_DIR%/}"
    # 测试模式禁止读真实 key：若环境设置了 WORKRO_INSTABOX_KEY_DIR，字面或 symlink 解析后落于其下一律拒绝
    if [ -n "${WORKRO_INSTABOX_KEY_DIR:-}" ]; then
      cfg="${WORKRO_INSTABOX_KEY_DIR%/}"
      real=$(cd "$kd" 2>/dev/null && pwd -P) || real="$kd"
      realcfg=$(cd "$cfg" 2>/dev/null && pwd -P) || realcfg="$cfg"
      case "$kd/" in "$cfg"/*) return 2 ;; esac
      case "$real/" in "$cfg"/*|"$realcfg"/*) return 2 ;; esac
    fi
    printf '%s/%s' "$kd" "$1"
  else
    cfg="${WORKRO_INSTABOX_KEY_DIR:-}"
    if [ -z "$cfg" ]; then
      echo "vm: 未设置 WORKRO_INSTABOX_KEY_DIR（Instabox 密钥目录），拒绝读取密钥" >&2
      return 2
    fi
    case "$cfg" in
      /*) ;;
      *) echo "vm: WORKRO_INSTABOX_KEY_DIR 须为绝对路径" >&2; return 2 ;;
    esac
    case "$cfg" in
      *..*) echo "vm: WORKRO_INSTABOX_KEY_DIR 不得含 .." >&2; return 2 ;;
    esac
    printf '%s/%s' "${cfg%/}" "$1"
  fi
}

# 读 key 并打印到 stdout（调用方只放进变量，不得 export、不得进 argv）；任何不合规一律 rc 2，不打印 key
# 外层包装负责关闭 xtrace（否则 key=... 赋值会被 bash -x 写进 stderr），返回前恢复
vm_key_read() { # <账户 id>
  local _xt=0 _rc
  case "$-" in *x*) _xt=1; set +x ;; esac
  _vm_key_read_impl "$@"; _rc=$?
  [ "$_xt" = 1 ] && set -x
  return "$_rc"
}
_vm_key_read_impl() {
  local LC_ALL=C
  local acct="$1" src key path sec dir ino1 ino2 svc_prefix
  vm_acct_ok "$acct" || return 2
  src=$(vm_account_field "$acct" key_source) || return 2
  case "$src" in
    file)
      path=$(vm_key_path "$acct") || return 2
      dir=$(dirname "$path")
      [ -d "$dir" ] || return 2
      [ "$(_vm_file_attr "$dir" perm)" = 700 ] || return 2
      [ "$(_vm_file_attr "$dir" uid)" = "$(id -u)" ] || return 2
      [ -L "$path" ] && return 2
      [ -f "$path" ] || return 2
      [ "$(_vm_file_attr "$path" perm)" = 600 ] || return 2
      [ "$(_vm_file_attr "$path" uid)" = "$(id -u)" ] || return 2
      ino1=$(_vm_file_attr "$path" ino)
      key=$(cat "$path" 2>/dev/null) || return 2
      # 读后复核：文件仍是同一个 inode、仍非 symlink、权限属主不变（防检查与读取之间被替换）
      ino2=$(_vm_file_attr "$path" ino)
      [ -n "$ino1" ] && [ "$ino1" = "$ino2" ] || return 2
      [ ! -L "$path" ] && [ "$(_vm_file_attr "$path" perm)" = 600 ] || return 2
      ;;
    keychain)
      svc_prefix="${WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX:-}"
      if [ -z "$svc_prefix" ]; then
        echo "vm: 未设置 WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX（Keychain 服务名前缀），拒绝读取密钥" >&2
        return 2
      fi
      case "$svc_prefix" in
        *[!A-Za-z0-9._-]*) echo "vm: WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX 含非法字符" >&2; return 2 ;;
      esac
      if vm_test_mode; then sec="${VM_TEST_SECURITY_BIN:-}"; else sec="/usr/bin/security"; fi
      [ -n "$sec" ] || return 2
      key=$("$sec" find-generic-password -s "${svc_prefix}.${acct}" -w 2>/dev/null) || return 2
      ;;
    *) return 2 ;;
  esac
  case "$key" in ""|*[!A-Za-z0-9_.-]*) return 2 ;; esac
  [ "${#key}" -le 512 ] || return 2
  printf '%s' "$key"
}

_vm_policy_load() {
  local pol="$_VM_HERE/../legion/policy.sh"
  type repo_local_only >/dev/null 2>&1 && return 0
  [ -f "$pol" ] || return 2
  # shellcheck disable=SC1090
  . "$pol"
}

vm_repo_guard() { # <仓路径>：出机判定（policy.sh repo_egress_verdict，与 VM 写者、云端派发同一函数，ADR-046）不是 allow 一律 rc 2，
  # 此后才允许 vm_call；记下仓路径供每次请求复核
  local abs
  _VM_REPO_CHECKED=""; _VM_REPO_PATH=""
  _vm_policy_load || return 2
  case "$(repo_egress_verdict "${1:-}" 2>/dev/null)" in
    allow) ;;
    not_listed) echo "vm: 该仓不在允许上云的仓库清单内（cloud-lane.md「上云指派」表），禁止任何外部请求" >&2; return 2 ;;
    *) echo "vm: 该仓为 local_only（或判定失败），禁止任何外部请求" >&2; return 2 ;;
  esac
  abs=$(cd "${1:-}" 2>/dev/null && pwd -P) || return 2
  _VM_REPO_PATH="$abs"
  _VM_REPO_CHECKED=1
}

# 已拥有机器的清理上下文：provider 每个动作是独立进程（source 本文件会把 guard 状态清空），delete 进程没有仓路径，
# 但它只处理跨进程租约记录里已经存在的机器（记录由先前通过 vm_repo_guard 的 create 写入）。
# 这个上下文只允许 DELETE /machines/<m_...> 与 GET /operations/<op_...>（_vm_call_impl 里强制），其余请求仍须 vm_repo_guard；
# 调用方必须先核实租约记录存在再调用本函数。
vm_cleanup_guard() { _VM_CLEANUP=1; _VM_REPO_CHECKED=1; _VM_REPO_PATH="(cleanup)"; }

# 每次请求前对 guard 记下的仓重新做出机判定（repo_egress_verdict）；任一不满足一律 rc 2、不发请求
_vm_repo_recheck() {
  [ "$_VM_CLEANUP" = 1 ] && return 0   # 清理上下文：方法与路径在 _vm_call_impl 里另行限制
  if [ "$_VM_REPO_CHECKED" != 1 ] || [ -z "$_VM_REPO_PATH" ]; then
    echo "vm: 未经 vm_repo_guard，拒绝请求" >&2; return 2
  fi
  _vm_policy_load || { _VM_REPO_CHECKED=""; return 2; }
  # 与 vm_repo_guard 同一判定（repo_egress_verdict）：local_only、被移出上云清单、清单消失、远端改成未列入的仓库都拒绝
  case "$(repo_egress_verdict "$_VM_REPO_PATH" 2>/dev/null)" in
    allow) ;;
    not_listed) echo "vm: 该仓已不在允许上云的仓库清单内（cloud-lane.md「上云指派」表），禁止任何外部请求" >&2; _VM_REPO_CHECKED=""; return 2 ;;
    *) echo "vm: 该仓为 local_only（或判定失败），禁止任何外部请求" >&2; _VM_REPO_CHECKED=""; return 2 ;;
  esac
}

# 发请求前的本地预检（仓策略、基址、key 可读）：全部在不碰网络的前提下完成，失败即 rc 2 = 确认未发送
vm_preflight() { # <账户>
  _vm_repo_recheck || return 2
  vm_api_base >/dev/null || return 2
  vm_key_read "$1" >/dev/null || { echo "vm: 账户 $1 的 key 不可用（来源、权限或字符集不合规）" >&2; return 2; }
}

vm_uuid() {
  local u
  u=$(uuidgen 2>/dev/null | tr 'A-Z' 'a-z')
  [ -n "$u" ] || u=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  printf '%s' "$u"
}

# curl 配置字符串转义；含 CR/LF 直接拒绝（否则能断行注入 url 等指令）
_vm_cq() {
  case "$1" in *$'\n'*|*$'\r'*) return 1 ;; esac
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

# vm_call <账户> <方法> <路径> [JSON 体] [Idempotency-Key] [X-Confirm-Delete 的机器 id]
# 单次请求，结果放 VM_CODE / VM_BODY / VM_RETRY_AFTER（429 时）；不要放进 $(...) 里调用，否则全局变量丢失。
# 外层包装关闭 xtrace，返回前恢复。
vm_call() {
  local _xt=0 _rc
  case "$-" in *x*) _xt=1; set +x ;; esac
  _vm_call_impl "$@"; _rc=$?
  [ "$_xt" = 1 ] && set -x
  return "$_rc"
}
_vm_call_impl() {
  local LC_ALL=C
  local acct="$1" method="$2" path="$3" body="${4:-}" idem="${5:-}" confirm="${6:-}"
  local base key tmp code ra cfg to qurl qbody qout qhdr curlbin trapped=0 nl=$'\n' left cap
  VM_CODE=""; VM_BODY=""; VM_RETRY_AFTER=""
  _vm_repo_recheck || return 2
  if [ "$_VM_CLEANUP" = 1 ]; then
    # 严格匹配：机器 id m_[A-Za-z0-9_-]+ 整串（不是前缀匹配，后面不得跟路径或查询）；操作 GET 允许 ?wait=Ns
    local _cre_m='^/machines/m_[A-Za-z0-9_-]+$' _cre_o='^/operations/op_[A-Za-z0-9_-]+(\?wait=[0-9]{1,3}s)?$'
    case "$method" in
      DELETE) [[ "$path" =~ $_cre_m ]] || { echo "vm: 清理上下文只允许删除机器与查询操作" >&2; return 2; } ;;
      GET) [[ "$path" =~ $_cre_o ]] || { echo "vm: 清理上下文只允许删除机器与查询操作" >&2; return 2; } ;;
      *) echo "vm: 清理上下文只允许删除机器与查询操作" >&2; return 2 ;;
    esac
  fi
  case "$method" in GET|POST|PUT|PATCH|DELETE) ;; *) return 2 ;; esac
  case "$path" in /*) ;; *) return 2 ;; esac
  case "$path" in *[!A-Za-z0-9_./?=:\&-]*) return 2 ;; esac
  case "$idem" in *[!A-Za-z0-9-]*) return 2 ;; esac
  case "$confirm" in *[!A-Za-z0-9_-]*) return 2 ;; esac
  if [ -n "$body" ]; then
    case "$body" in "{"*|"["*) ;; *) return 2 ;; esac
    case "$body" in *$'\n'*|*$'\r'*) return 2 ;; esac
  fi
  # 超时只允许 1..4 位整数
  to="${VM_HTTP_TIMEOUT:-60}"
  case "$to" in ""|*[!0-9]*) to=60 ;; esac
  [ "${#to}" -le 4 ] && [ "$((10#$to))" -ge 1 ] || to=60
  to=$((10#$to))
  # 只在等待操作的范围内，把客户端超时收成剩余时间加余量（2 秒）。
  # 范围外的普通请求（建后核对、创建 / 删除请求本身）保持 VM_HTTP_TIMEOUT。
  if [ "${_VM_DL_SCOPE:-0}" = 1 ]; then
    left=$(_vm_deadline_left)
    if [ -n "$left" ]; then
      if [ "$left" -le 0 ]; then cap=2; else cap=$((left + 2)); fi
      [ "$to" -le "$cap" ] || to=$cap
      [ "$to" -ge 1 ] || to=1
    fi
  fi
  base=$(vm_api_base) || return 2
  key=$(vm_key_read "$acct") || { echo "vm: 账户 ${acct} 的 key 不可用（来源、权限或字符集不合规）" >&2; return 2; }
  qurl=$(_vm_cq "${base}${path}") || return 2
  if [ -n "$body" ]; then qbody=$(_vm_cq "$body") || return 2; fi
  if vm_test_mode; then curlbin=$(command -v curl) || return 2; else curlbin=/usr/bin/curl; fi
  [ -x "$curlbin" ] || return 2
  tmp=$(mktemp -d "${TMPDIR:-/tmp}/vm-call.XXXXXX") || return 2
  # 临时目录路径要写进 curl 配置：只接受朴素字符，其余一律拒绝（并清理）
  case "$tmp" in *[!A-Za-z0-9_./-]*) rm -rf "$tmp"; echo "vm: TMPDIR 含不支持的字符" >&2; return 2 ;; esac
  qout=$(_vm_cq "$tmp/body"); qhdr=$(_vm_cq "$tmp/hdr")
  # 被信号打断时也清理临时目录（只在调用方没设这些 trap 时才装，退出后撤掉）
  if [ -z "$(trap -p INT TERM HUP)" ]; then trapped=1; trap "rm -rf '$tmp'; exit 1" INT TERM HUP; fi
  cfg="url = \"${qurl}\"${nl}request = \"${method}\"${nl}header = \"X-API-Key: ${key}\"${nl}"
  [ -n "$idem" ] && cfg="${cfg}header = \"Idempotency-Key: ${idem}\"${nl}"
  [ -n "$confirm" ] && cfg="${cfg}header = \"X-Confirm-Delete: ${confirm}\"${nl}"
  [ -n "$body" ] && cfg="${cfg}header = \"Content-Type: application/json\"${nl}data-binary = \"${qbody}\"${nl}"
  cfg="${cfg}silent${nl}show-error${nl}max-time = ${to}${nl}connect-timeout = 10${nl}output = \"${qout}\"${nl}dump-header = \"${qhdr}\"${nl}write-out = \"%{http_code}\"${nl}"
  key=""
  VM_SENT=1
  code=$(printf '%s' "$cfg" | env -i PATH=/usr/bin:/bin "$curlbin" -q -K - 2>/dev/null)
  cfg=""
  VM_CODE="$code"
  case "$VM_CODE" in [0-9][0-9][0-9]) ;; *) VM_CODE="000" ;; esac
  VM_BODY=$(cat "$tmp/body" 2>/dev/null)
  if [ "$VM_CODE" = 429 ]; then
    ra=$(printf '%s' "$VM_BODY" | jq -r '(.retryAfterSeconds // .error.retryAfterSeconds // empty) | tostring' 2>/dev/null)
    case "$ra" in ""|*[!0-9]*) ra=$(grep -i '^retry-after:' "$tmp/hdr" 2>/dev/null | tail -1 | tr -dc '0-9') ;; esac
    case "$ra" in ""|*[!0-9]*) ra=30 ;; esac
    [ "${#ra}" -le 5 ] && [ "$ra" -le 3600 ] || ra=3600
    VM_RETRY_AFTER="$ra"
  fi
  rm -rf "$tmp"
  [ "$trapped" = 1 ] && trap - INT TERM HUP
  [ "$VM_CODE" != "000" ] || return 6
  return 0
}

# vm_mutate：变更类请求。同一次尝试只生成一个 Idempotency-Key（可由调用方传入以跨进程复用），
# 502/503/504 与网络错误最多重试 VM_RETRIES（默认 3）次且复用该 key；耗尽后 VM_UNKNOWN=1（结果未知，调用方须保守处理）。
# 429：不重试，若已 source lease.sh 则记冷却（retryAfterSeconds 之内不再分配该账户）。
# VM_SENT=1 表示至少有一次请求真正交给了 curl；rc 2 且 VM_SENT=0 即确认未发送。
vm_mutate() { # <账户> <方法> <路径> [体] [idem] [confirm]
  local acct="$1" method="$2" path="$3" body="${4:-}" idem="${5:-}" confirm="${6:-}" n=0 max rc left
  max="${VM_RETRIES:-3}"
  case "$max" in ""|*[!0-9]*) max=3 ;; esac
  [ -n "$idem" ] || idem=$(vm_uuid)
  VM_IDEM="$idem"; VM_UNKNOWN=0; VM_SENT=0; VM_AMBIG=0
  while :; do
    n=$((n + 1))
    # 预算耗尽后不再发下一轮重试（第一发仍允许）。这一发的客户端超时不在这里收紧，收紧只发生在等待范围内。
    if [ "$n" -gt 1 ]; then
      left=$(_vm_deadline_left)
      if [ -n "$left" ] && [ "$left" -le 0 ]; then VM_UNKNOWN=1; return 6; fi
    fi
    vm_call "$acct" "$method" "$path" "$body" "$idem" "$confirm"; rc=$?
    [ "$rc" = 2 ] && return 2
    case "$VM_CODE" in
      000|502|503|504)
        # 这次请求结果不确定（可能已在服务端生效）：后续即使收到拒绝，也不能证明整个尝试没有副作用
        VM_AMBIG=1
        if [ "$n" -lt "$max" ]; then sleep "${VM_BACKOFF:-1}"; continue; fi
        VM_UNKNOWN=1; return 6 ;;
      429)
        if type lease_cooldown_set >/dev/null 2>&1; then
          lease_cooldown_set "$acct" "$VM_RETRY_AFTER" || echo "vm: 429 冷却写入失败（账户 ${acct}），该账户可能被立即再次分配" >&2
        fi
        return 0 ;;
    esac
    return 0
  done
}

# 从现在起算 VM_OP_DEADLINE 秒。未设置或非法时解除预算（vm_wait_op 退回按次数轮询）。
# 建机、删机各武装一次；同一次删机链路里后续等待读剩余时间，不再各算一段满额。
# 武装只记下预算原点。客户端超时的收紧要等 _vm_deadline_enter 进入等待范围。
_vm_deadline_arm() {
  case "${VM_OP_DEADLINE:-}" in
    ""|*[!0-9]*)
      _VM_DL_ORIGIN=""
      _VM_DL_BUDGET=""
      ;;
    *)
      _VM_DL_ORIGIN=$SECONDS
      _VM_DL_BUDGET=$((10#$VM_OP_DEADLINE))
      ;;
  esac
}
# 剩余整秒。未武装时打印空串；0 表示已经到点。
_vm_deadline_left() {
  local elapsed left
  case "${VM_OP_DEADLINE:-}" in
    ""|*[!0-9]*) printf ''; return 0 ;;
  esac
  case "${_VM_DL_ORIGIN:-}" in
    ""|*[!0-9]*) printf ''; return 0 ;;
  esac
  case "${_VM_DL_BUDGET:-}" in
    ""|*[!0-9]*) printf ''; return 0 ;;
  esac
  elapsed=$((SECONDS - _VM_DL_ORIGIN))
  [ "$elapsed" -ge 0 ] || elapsed=0
  left=$((_VM_DL_BUDGET - elapsed))
  [ "$left" -gt 0 ] || left=0
  printf '%s' "$left"
}
# 进入等待范围：必要时武装，并让这一轮里的 vm_call 按剩余时间收紧超时。
# 已有预算则接着用（删机链路的下一次等待），不重新算满额。
_vm_deadline_enter() {
  _VM_DL_SCOPE_SAVED=${_VM_DL_SCOPE:-0}
  _VM_DL_ENTERED=1
  case "${VM_OP_DEADLINE:-}" in
    ""|*[!0-9]*)
      _VM_DL_SCOPE=0
      return 0
      ;;
  esac
  case "${_VM_DL_ORIGIN:-}" in
    ""|*[!0-9]*) _vm_deadline_arm ;;
  esac
  _VM_DL_SCOPE=1
}
# 离开等待范围：恢复进入前的范围标志。不清除预算原点，同一次删机链路的下一次等待继续用剩余时间。
_vm_deadline_leave() {
  [ "${_VM_DL_ENTERED:-0}" = 1 ] || return 0
  _VM_DL_SCOPE=${_VM_DL_SCOPE_SAVED:-0}
  _VM_DL_ENTERED=0
}
# 解除武装：预算与等待范围一起清掉。建机成功后、建后核对之前调用；删机整段结束时也调用。
_vm_deadline_disarm() {
  _VM_DL_ORIGIN=""
  _VM_DL_BUDGET=""
  _VM_DL_SCOPE=0
  _VM_DL_ENTERED=0
  _VM_DL_SCOPE_SAVED=0
}
# 睡这么多秒，但不超过剩余时间；未武装时照睡。剩余为 0 则不睡。
_vm_sleep_bound() {
  local want="$1" left
  case "$want" in ""|*[!0-9]*) return 0 ;; esac
  [ "$want" -gt 0 ] || return 0
  left=$(_vm_deadline_left)
  if [ -n "$left" ]; then
    [ "$left" -gt 0 ] || return 0
    [ "$want" -le "$left" ] || want=$left
  fi
  [ "$want" -gt 0 ] && sleep "$want"
}

# 诊断行只含操作标识、机器标识、状态、秒数或状态码与错误类型。
# 服务端可控的状态与错误类型先按白名单收窄，再打码。行尾换行由 printf 写上，不依赖 sed。
_vm_scrub_line() {
  sed -E \
    -e 's/ibk_[A-Za-z0-9_.-]+/ibk_***/g' \
    -e 's/(sk|ghp|gho|ghu|ghs|ghr)[-_][A-Za-z0-9_-]{16,}/***/g' \
    -e 's/[Bb]earer +[A-Za-z0-9._~+\/=-]+/Bearer ***/g' \
    -e 's/[A-Za-z0-9_-]{40,}/***/g'
}
# 只保留 [A-Za-z0-9._-]，截到 40 字符。空则「未知」。
_vm_narrow() {
  local s="$1" out
  out=$(printf '%s' "$s" | LC_ALL=C tr -cd 'A-Za-z0-9._-' | LC_ALL=C cut -c 1-40)
  [ -n "$out" ] || out="未知"
  printf '%s' "$out"
}
# 入参是一行正文（可含换行）。打码后恰好写出一行，并以换行结束。
_vm_diag_emit() {
  local scrubbed
  scrubbed=$(printf '%s' "$1" | tr -d '\n\r' | _vm_scrub_line | tr -d '\n\r')
  printf '%s\n' "$scrubbed" >&2
}
_vm_op_diag() { # <op> <机器> <状态> <已等待秒>
  local op="$1" mid="$2" st="$3" sec="$4"
  [ -n "$mid" ] || mid="未知"
  st=$(_vm_narrow "$st")
  case "$sec" in ""|*[!0-9]*) sec=0 ;; esac
  _vm_diag_emit "$(printf 'vm: 操作 %s 机器 %s 最后状态 %s 已等待 %s 秒' "$op" "$mid" "$st" "$sec")"
}
vm_delete_unexpected() { # <机器> [附加短语]：非预期删机状态，一行状态码与遮蔽后的错误类型
  local mid="$1" extra="${2:-}" code et
  code="${VM_CODE:-000}"
  case "$code" in [0-9][0-9][0-9]) ;; *) code=000 ;; esac
  et=$(printf '%s' "${VM_BODY:-}" | jq -r '.error.code // .error.type // empty' 2>/dev/null)
  et=$(_vm_narrow "$et")
  _vm_diag_emit "$(printf 'vm: 删除 机器 %s 失败 HTTP %s 错误类型 %s%s' "$mid" "$code" "$et" "$extra")"
}
_vm_conflict_opid() {
  local o
  o=$(printf '%s' "${VM_BODY:-}" | jq -r '.error.operationId // empty' 2>/dev/null | tr -d '\n\r')
  case "$o" in op_*) ;; *) printf ''; return 0 ;; esac
  case "$o" in *[!A-Za-z0-9_-]*) printf ''; return 0 ;; esac
  printf '%s' "$o"
}
_vm_take_machine() { # 轮询体里的 machineId 合法才覆盖 VM_OP_MACHINE
  local m2
  m2=$(printf '%s' "${VM_BODY:-}" | jq -r '.machineId // empty' 2>/dev/null)
  case "$m2" in m_*) ;; *) return 0 ;; esac
  case "$m2" in *[!A-Za-z0-9_-]*) return 0 ;; esac
  VM_OP_MACHINE="$m2"
}

# 等操作结束。
# 设置了 VM_OP_DEADLINE（秒）时按已武装的截止时间轮询：queued / running 一直查，直到 succeeded、failed 或超过总时限。
#   尚未武装时从本次调用起算。同一次删机链路里后一次等待接着用剩余时间，不重新算满额。
#   进入时 _vm_deadline_enter，任意返回前 _vm_deadline_leave：离开后普通请求不再被收紧，预算原点保留。
#   每一轮服务端等待不超过剩余时间；等待范围内的客户端超时在 vm_call 里收成剩余时间加 2 秒。计时用 SECONDS。
#   长轮询上限为 VM_OP_WAIT（缺省 25，最大 999）。非终态两轮之间至少隔 VM_OP_MIN_INTERVAL 秒（缺省 2）；这一轮已经等满则不再睡。
#   网络错误、5xx、429 不立即放弃，连续失败上限 VM_OP_RETRIES（缺省 5），429 按 retryAfterSeconds 退避，耗时计入总时限。
#   超时、重试耗尽或停在非终态时 VM_OP_STATE=unknown，并向标准错误写一行诊断。明确 failed 同样写一行。成功不写。
#   这三种异常返回同样已经离开等待范围（预算仍保留给同一次删机的下一次等待）。
#   此模式下 VM_OP_POLLS 不再生效（已被截止时间取代；provider 把未设置的 VM_OP_DEADLINE 缺省为 600）。
# 未设置 VM_OP_DEADLINE 时仍按 VM_OP_POLLS（默认 3）收束，且不写诊断。这是直接调用 lease_vm_create / vm_wait_op 的兼容
#   （tests/smoke-vm-api.sh 不经 provider 入口，CI 单脚本 15 分钟上限，不能改成缺省再空等 600 秒）。
# 参数：账户、操作 ID（op_...）、可选的已知 state（已是终态就不再轮询）、可选的已知机器 ID。
# 结果：VM_OP_STATE（succeeded|failed|unknown）、VM_OP_MACHINE、VM_OP_WAITED（秒）、VM_OP_LAST（最后看到的状态）。
# rc 2 = 本地配置不合法。unknown 不是成功，调用方必须当结果未知。
vm_wait_op() { # <账户> <op id> [初始 state] [已知机器 id]
  local rc=0
  _vm_wait_op_body "$@"; rc=$?
  _vm_deadline_leave
  return "$rc"
}
_vm_wait_op_body() {
  local acct="$1" op="${2:-}" st="${3:-}" mid="${4:-}"
  local n=0 polls rc waitq remain thiswait round spent miniv bo waited fails maxfail last mode=""
  VM_OP_STATE=unknown
  VM_OP_MACHINE="$mid"
  VM_OP_WAITED=0
  VM_OP_LAST="${st:-}"
  case "$op" in op_*) ;; *) return 2 ;; esac
  case "$op" in *[!A-Za-z0-9_-]*) return 2 ;; esac
  case "$mid" in *[!A-Za-z0-9_-]*) return 2 ;; esac
  case "$st" in
    succeeded|failed)
      VM_OP_STATE="$st"
      VM_OP_LAST="$st"
      if [ "$st" = failed ] && [ -n "${VM_OP_DEADLINE:-}" ]; then _vm_op_diag "$op" "$mid" failed 0; fi
      return 0 ;;
  esac
  waitq="${VM_OP_WAIT:-25}"
  case "$waitq" in ""|*[!0-9]*) waitq=25 ;; esac
  waitq=$((10#$waitq))
  [ "$waitq" -le 999 ] || waitq=999
  case "${VM_OP_DEADLINE:-}" in
    ""|*[!0-9]*) mode=polls ;;
    *) mode=deadline ;;
  esac
  if [ "$mode" = polls ]; then
    polls="${VM_OP_POLLS:-3}"
    case "$polls" in ""|*[!0-9]*) polls=3 ;; esac
    while [ "$n" -lt "$polls" ]; do
      n=$((n + 1))
      vm_call "$acct" GET "/operations/${op}?wait=${waitq}s"; rc=$?
      [ "$rc" = 2 ] && return 2
      if [ "$rc" = 0 ] && [ "$VM_CODE" = 200 ]; then
        st=$(printf '%s' "$VM_BODY" | jq -r '.state // empty' 2>/dev/null)
        VM_OP_LAST="$st"
        case "$st" in
          succeeded|failed)
            VM_OP_STATE="$st"
            _vm_take_machine
            return 0 ;;
        esac
      else
        sleep "${VM_BACKOFF:-1}"
      fi
    done
    return 0
  fi
  _vm_deadline_enter
  miniv="${VM_OP_MIN_INTERVAL:-2}"
  case "$miniv" in ""|*[!0-9]*) miniv=2 ;; esac
  miniv=$((10#$miniv))
  fails=0
  maxfail="${VM_OP_RETRIES:-5}"
  case "$maxfail" in ""|*[!0-9]*) maxfail=5 ;; esac
  maxfail=$((10#$maxfail))
  [ "$maxfail" -ge 1 ] || maxfail=5
  last="$st"
  [ -n "$last" ] || last="未知"
  while :; do
    waited=$((SECONDS - _VM_DL_ORIGIN))
    [ "$waited" -ge 0 ] || waited=0
    VM_OP_WAITED=$waited
    remain=$((_VM_DL_BUDGET - waited))
    if [ "$remain" -le 0 ]; then
      VM_OP_STATE=unknown
      VM_OP_LAST="$last"
      _vm_op_diag "$op" "$VM_OP_MACHINE" "$last" "$waited"
      return 0
    fi
    thiswait=$waitq
    [ "$thiswait" -le "$remain" ] || thiswait=$remain
    round=$SECONDS
    vm_call "$acct" GET "/operations/${op}?wait=${thiswait}s"; rc=$?
    [ "$rc" = 2 ] && return 2
    if [ "$rc" != 0 ] || [ "${VM_CODE:-000}" = 000 ] || [ "$VM_CODE" = 429 ]; then
      fails=$((fails + 1))
      if [ "$fails" -ge "$maxfail" ]; then
        waited=$((SECONDS - _VM_DL_ORIGIN)); [ "$waited" -ge 0 ] || waited=0
        VM_OP_WAITED=$waited
        VM_OP_STATE=unknown; VM_OP_LAST="$last"
        _vm_op_diag "$op" "$VM_OP_MACHINE" "$last" "$waited"
        return 0
      fi
      if [ "${VM_CODE:-}" = 429 ]; then
        bo="${VM_RETRY_AFTER:-}"
        case "$bo" in ""|*[!0-9]*) bo="${VM_BACKOFF:-1}" ;; esac
      else
        bo="${VM_BACKOFF:-1}"
        case "$bo" in ""|*[!0-9]*) bo=1 ;; esac
      fi
      _vm_sleep_bound "$bo"
      continue
    fi
    case "$VM_CODE" in
      5[0-9][0-9])
        fails=$((fails + 1))
        if [ "$fails" -ge "$maxfail" ]; then
          waited=$((SECONDS - _VM_DL_ORIGIN)); [ "$waited" -ge 0 ] || waited=0
          VM_OP_WAITED=$waited
          VM_OP_STATE=unknown; VM_OP_LAST="$last"
          _vm_op_diag "$op" "$VM_OP_MACHINE" "$last" "$waited"
          return 0
        fi
        bo="${VM_BACKOFF:-1}"
        case "$bo" in ""|*[!0-9]*) bo=1 ;; esac
        _vm_sleep_bound "$bo"
        continue ;;
    esac
    if [ "$VM_CODE" != 200 ]; then
      last="http${VM_CODE}"
      waited=$((SECONDS - _VM_DL_ORIGIN)); [ "$waited" -ge 0 ] || waited=0
      VM_OP_WAITED=$waited
      VM_OP_STATE=unknown; VM_OP_LAST="$last"
      _vm_op_diag "$op" "$VM_OP_MACHINE" "$last" "$waited"
      return 0
    fi
    fails=0
    last=$(printf '%s' "$VM_BODY" | jq -r '.state // empty' 2>/dev/null)
    [ -n "$last" ] || last="未知"
    VM_OP_LAST="$last"
    _vm_take_machine
    case "$last" in
      succeeded|failed)
        VM_OP_STATE="$last"
        waited=$((SECONDS - _VM_DL_ORIGIN)); [ "$waited" -ge 0 ] || waited=0
        VM_OP_WAITED=$waited
        if [ "$last" = failed ]; then _vm_op_diag "$op" "$VM_OP_MACHINE" failed "$waited"; fi
        return 0 ;;
    esac
    # 非终态：这一轮耗时已经达到最小间隔就不再睡，否则补到下限，且不超过剩余时间。
    spent=$((SECONDS - round))
    [ "$spent" -ge 0 ] || spent=0
    if [ "$miniv" -gt "$spent" ]; then _vm_sleep_bound $((miniv - spent)); fi
  done
}

# 解读刚刚一次 DELETE 的 VM_CODE。返回 0 删除已确认 / 5 失败 / 2 本地错误 /
# 9 冲突操作已结束，调用方须用新的 Idempotency-Key 再删一次（VM_CONFLICT_OP 为那个操作）。
# allow=1 才对 409 operation_conflict 做等待；allow=0 时再遇到 409 按非预期状态报告，不再等。
# 删除操作本身 failed 时 VM_DELETE_RETRY=1（同一幂等键会重放失败，调用方应丢掉旧键）。
vm_apply_delete() { # <账户> <机器> <allow 0|1>
  local acct="$1" mid="$2" allow="${3:-0}" opid ostate wrc et cop
  VM_DELETE_RETRY=0
  VM_CONFLICT_OP=""
  case "${VM_CODE:-}" in
    404) return 0 ;;
    2??)
      opid=$(printf '%s' "${VM_BODY:-}" | jq -r '.id // empty' 2>/dev/null)
      ostate=$(printf '%s' "${VM_BODY:-}" | jq -r '.state // empty' 2>/dev/null)
      case "$opid" in
        op_*) case "$opid" in *[!A-Za-z0-9_-]*) vm_delete_unexpected "$mid" " 操作标识无效"; return 5 ;; esac ;;
        *) vm_delete_unexpected "$mid" " 缺少操作标识"; return 5 ;;
      esac
      if type lease_set >/dev/null 2>&1 && [ -n "${LEASE_DIR:-}" ] && [ -d "$LEASE_DIR" ]; then
        lease_set state deleting || true
      fi
      vm_wait_op "$acct" "$opid" "$ostate" "$mid"; wrc=$?
      [ "$wrc" = 2 ] && return 2
      case "$VM_OP_STATE" in
        succeeded) return 0 ;;
        failed) VM_DELETE_RETRY=1; return 5 ;;
        *) return 5 ;;
      esac ;;
    409)
      et=$(printf '%s' "${VM_BODY:-}" | jq -r '.error.code // empty' 2>/dev/null | tr -d '\n\r')
      cop=$(_vm_conflict_opid)
      if [ "$allow" = 1 ] && [ "$et" = operation_conflict ]; then
        if [ -z "$cop" ]; then vm_delete_unexpected "$mid" " 缺少操作标识"; return 5; fi
        VM_CONFLICT_OP="$cop"
        vm_wait_op "$acct" "$cop" "" "$mid"; wrc=$?
        [ "$wrc" = 2 ] && return 2
        case "$VM_OP_STATE" in
          succeeded|failed) return 9 ;;
          *)
            _vm_diag_emit "$(printf 'vm: 删除 机器 %s 失败 HTTP 409 操作 %s' "$mid" "$cop")"
            return 5 ;;
        esac
      fi
      if [ -n "$cop" ]; then vm_delete_unexpected "$mid" " 操作 ${cop}"; else vm_delete_unexpected "$mid"; fi
      return 5 ;;
    *)
      vm_delete_unexpected "$mid"
      return 5 ;;
  esac
}

vm_list() { # <账户> → VM_BODY（GET /machines）
  vm_call "$1" GET /machines
}

# ---------- 直接执行 ----------
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -u
  case "${1:-}" in
    install-id) vm_install_id || exit 2; echo ;;
    base) vm_api_base || exit 2; echo ;;
    key-check) # 只报 rc，不打印 key
      vm_key_read "${2:-}" >/dev/null; exit $? ;;
    call) # call <仓> <账户> <方法> <路径> [体]
      vm_repo_guard "${2:-}" || exit 2
      vm_call "${3:-}" "${4:-}" "${5:-}" "${6:-}"; rc=$?
      printf '%s\n%s\n' "${VM_CODE}" "${VM_BODY}"; exit $rc ;;
    *) echo "用法: instabox-api.sh install-id|base|key-check <账户>|call <仓> <账户> <方法> <路径> [体]" >&2; exit 2 ;;
  esac
fi
