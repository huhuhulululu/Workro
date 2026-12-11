#!/usr/bin/env bash
# suite-entry.sh: 在单台租用的免费档 VM 上无凭据运行完整测试套件（Workro 远端测试入口）。
# 兼容 macOS（bash 3.2 / BSD 工具 / python 3.9）与 Linux。
#
# 用法：
#   suite-entry.sh --tarball <导出树 tar 路径> --suite-cmd <命令串> [--timeout <秒，缺省 1200>]
#   必需环境：WORKRO_VM_SSH_KEY（本机私钥文件，仅用 -i 显式传给 ssh/scp，不用默认身份与 agent）、
#             WORKRO_VM_REPO（本仓目录；建机与查机前由辅助脚本的 vm_repo_guard 做出机判定，删机走 vm_cleanup_guard）、
#             WORKRO_VM_STATE_BASE（非测试模式必填的 VM 状态根目录，绝对路径且不含 ..，未设以 30 拒绝）
#   可选环境：WORKRO_VM_SSH_USER、WORKRO_VM_SSH_PORT、
#             VM_STATE（与辅助脚本同一规则：非测试模式只接受 WORKRO_VM_STATE_BASE 之下，否则以 30 拒绝）、
#             WORKRO_VM_PRECREATE_WAIT_SECS（建机前固定等待，缺省 30，计入总时限）、
#             WORKRO_VM_DELETE_TIMEOUT（清理时唯一一次删机的时限，缺省 90，上限 120；
#             在总时限之外单独计时，超时后仍要尝试删机）、
#             VM_DELETE_AFTER（服务端到期删机秒数，即 deleteAfterSeconds；下限为 --timeout + 600，
#             低于下限一律抬到下限，免得套件运行中机器被服务端删掉；上限为服务端允许的 86400）
#   --timeout 上限：--timeout + 600 不得超过 86400（即 --timeout 至多 85800），否则以 64 拒绝。
#   最坏总耗时：--timeout + 120 秒（删机）+ 约 3 秒（子进程收尾）；未建机时为 --timeout + 30 秒（释放租约）+ 约 3 秒。
#   仅测试用：WORKRO_SUITE_TEST_ONLY_LEASE_SH（替换租机辅助脚本路径；生产环境不得设置）。
#             只在 VM_TEST_API 是辅助脚本接受的回环测试通道（http://127.0.0.1:端口 或 http://localhost:端口，
#             端口 1..65535）时生效，否则以 64 拒绝运行。
#             未设置时只用本脚本所在目录的 lease.sh，不查 PATH。
#
# 退出码：
#   0    远端套件在 VM 上实际执行并退出 0，且删机已确认
#   N    远端套件自身的非零退出码（1..255，下列基础设施码除外）
#   30   占位或租约失败：占位已被保留（retained）、占位忙、租约失败、建机失败（确认未建机或未拿到机器）；
#        建机 POST 本身被 401/403/429 拒绝（确认未建机）也是 30。建机轮询、查机、删机阶段的 401/403/429 见 33
#   31   tarball 不可读或上传失败
#   32   远端准备失败：无 SSH 密钥、未报告主机、远端 Python 无 tarfile data 过滤器、解包拒收、
#        SSH 失败、缺少退出哨兵；或套件退出码与基础设施码相同（原码写在 stderr）
#   33   删机未得到服务端确认（任何失败）；保留标记留在占位里，占位不再自动回收。
#        也包括可能已建机之后（建机轮询、查机、删机及其轮询）遇 401/403/429：此后不再发任何请求，含删机
#   64   用法错误
#   124  超过总时限（脚本启动即计时，覆盖等待、租约、建机、查机、上传与执行）
#   129/130/143  收到 HUP/INT/TERM（删机仍照常尝试一次；未确认则改为 33）
#   基础设施码集合：30 31 32 33 64 124 129 130 143。
#
# 状态模型（失败关闭）：
#   - 只有一个占位：$VM_STATE/suite-entry/slot（mkdir 占有，内含 pid）。同一时刻只有一台 VM。
#   - 建机调用之前先在占位里写入 retained 标记；只有删机得到服务端确认后才删除标记。
#     其他任何结束方式（信号、SIGKILL、崩溃、超时、删机结果未知）都会留下标记。
#   - 有标记的占位永远不会被自动回收；下次运行以 30 退出并报告保留的占位个数。
#     运维核对 VM 已删除（lease.sh list）后，手工删除 slot 目录即可恢复。
#   - 无标记且 pid 已死的占位（建机前就中断）可自动回收；无 pid 文件的占位按忙处理。
#   - 清理开始即 trap '' INT TERM HUP；删机只尝试一次（有上限），不重试。
#   - 本次运行任何请求一旦得到 401/403/429，此后不再发送任何请求，包括清理删机：保留标记，退出 33，
#     机器（如已创建）留给服务端按 deleteAfterSeconds 到期删除。唯一例外：建机 POST 本身被 401/403/429 拒绝
#     （确认未建机），清除标记并退出 30。
#   - 手工清除：先用 lease.sh list 或服务端控制台核对机器已不存在（例如进程恰在写标记与建机之间被 SIGKILL，
#     或退避后等到服务端到期删除），再 rm -rf "$VM_STATE/suite-entry/slot"。
#
# 运维提示：解包前拒收所有指向含 '..' 的符号链接（包括仍在目录内的相对链接）、绝对链接、
#   设备文件、越界路径，并对包大小、条目数、声明总大小设上限；远端必须有带 data 过滤器的 Python。
#   stderr 转发前把主机、用户名和机器 id 替换为占位符。

set -u

_SUITE_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
_SUITE_MAX_STDOUT_BYTES=1048576
_SUITE_DELETE_TIMEOUT_MAX=120   # 清理删机时限上限（秒），不论 WORKRO_VM_DELETE_TIMEOUT 设多大
_SUITE_MAX_TAR_BYTES="${WORKRO_VM_MAX_TAR_BYTES:-268435456}"
_SUITE_MAX_TAR_MEMBERS="${WORKRO_VM_MAX_TAR_MEMBERS:-50000}"
_SUITE_MAX_TAR_EXTRACT_BYTES="${WORKRO_VM_MAX_TAR_EXTRACT_BYTES:-1073741824}"
case "$_SUITE_MAX_TAR_BYTES" in ""|*[!0-9]*) _SUITE_MAX_TAR_BYTES=268435456 ;; esac
case "$_SUITE_MAX_TAR_MEMBERS" in ""|*[!0-9]*) _SUITE_MAX_TAR_MEMBERS=50000 ;; esac
case "$_SUITE_MAX_TAR_EXTRACT_BYTES" in ""|*[!0-9]*) _SUITE_MAX_TAR_EXTRACT_BYTES=1073741824 ;; esac
_SUITE_MAX_TAR_BYTES=$((10#$_SUITE_MAX_TAR_BYTES))
_SUITE_MAX_TAR_MEMBERS=$((10#$_SUITE_MAX_TAR_MEMBERS))
_SUITE_MAX_TAR_EXTRACT_BYTES=$((10#$_SUITE_MAX_TAR_EXTRACT_BYTES))
[ "$_SUITE_MAX_TAR_BYTES" -ge 1 ] || _SUITE_MAX_TAR_BYTES=268435456
[ "$_SUITE_MAX_TAR_MEMBERS" -ge 1 ] || _SUITE_MAX_TAR_MEMBERS=50000
[ "$_SUITE_MAX_TAR_EXTRACT_BYTES" -ge 1 ] || _SUITE_MAX_TAR_EXTRACT_BYTES=1073741824

_usage() {
  echo "用法: suite-entry.sh --tarball <tar路径> --suite-cmd <命令串> [--timeout <秒，缺省 1200>]" >&2
}
_die() { # <rc> <消息>
  echo "suite-entry: $2" >&2
  exit "$1"
}
_num_or() { # <值> <缺省>
  case "${1:-}" in ""|*[!0-9]*) printf '%s' "$2" ;; *) printf '%s' "$((10#$1))" ;; esac
}

# ---------- 参数解析 ----------
TARBALL=""
SUITE_CMD=""
TIMEOUT_S="1200"
[ $# -gt 0 ] || { _usage; exit 64; }
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) _usage; exit 64 ;;
    --tarball|--suite-cmd|--timeout)
      [ $# -ge 2 ] || { echo "suite-entry: $1 缺少参数" >&2; _usage; exit 64; }
      case "$1" in
        --tarball) TARBALL="$2" ;;
        --suite-cmd) SUITE_CMD="$2" ;;
        --timeout) TIMEOUT_S="$2" ;;
      esac
      shift 2
      ;;
    --tarball=*) TARBALL="${1#--tarball=}"; shift ;;
    --suite-cmd=*) SUITE_CMD="${1#--suite-cmd=}"; shift ;;
    --timeout=*) TIMEOUT_S="${1#--timeout=}"; shift ;;
    *) echo "suite-entry: 未知参数: $1" >&2; _usage; exit 64 ;;
  esac
done
if [ -z "$TARBALL" ] || [ -z "$SUITE_CMD" ]; then
  echo "suite-entry: 必须提供 --tarball 与 --suite-cmd" >&2
  _usage
  exit 64
fi
case "$TIMEOUT_S" in ""|*[!0-9]*) _die 64 "--timeout 须为正整数" ;; esac
[ "${#TIMEOUT_S}" -le 6 ] || _die 64 "--timeout 超出允许范围"
TIMEOUT_S=$((10#$TIMEOUT_S))
_SUITE_DELETE_AFTER_MAX=86400   # 服务端 deleteAfterSeconds 上限（lease.sh 建机请求体说明：60..86400）
_SUITE_DELETE_AFTER_MARGIN=600  # 到期删机至少比总时限晚这么多秒（覆盖清理删机 120 秒与收尾）
if [ "$TIMEOUT_S" -lt 1 ] || [ $((TIMEOUT_S + _SUITE_DELETE_AFTER_MARGIN)) -gt "$_SUITE_DELETE_AFTER_MAX" ]; then
  _die 64 "--timeout 须在 1..$((_SUITE_DELETE_AFTER_MAX - _SUITE_DELETE_AFTER_MARGIN)) 秒之间（服务端到期删机须晚于总时限 ${_SUITE_DELETE_AFTER_MARGIN} 秒，且不超过上限 ${_SUITE_DELETE_AFTER_MAX}）"
fi

case "$TARBALL" in *$'\n'*|*$'\r'*) _die 31 "--tarball 路径含非法换行字符" ;; esac
[ -f "$TARBALL" ] && [ -r "$TARBALL" ] || _die 31 "tarball 不存在或不可读"
_tar_dir="$(cd "$(dirname "$TARBALL")" 2>/dev/null && pwd -P)" || _die 31 "无法解析 tarball 物理目录"
TARBALL_ABS="${_tar_dir}/$(basename "$TARBALL")"
[ -f "$TARBALL_ABS" ] && [ -r "$TARBALL_ABS" ] || _die 31 "tarball 解析后不可读"

# 仅测试用的辅助脚本替换路径，只在辅助脚本自己的测试通道（VM_TEST_API）已设时生效
# 规则与 instabox-api.sh 的 vm_api_base 相同：整串匹配回环地址，端口 1..65535
_suite_loopback_test_api() {
  local re='^http://(127\.0\.0\.1|localhost):([0-9]{1,5})(/[A-Za-z0-9._/-]*)?$' port
  [[ "${VM_TEST_API:-}" =~ $re ]] || return 1
  port="${BASH_REMATCH[2]}"
  [ "$((10#$port))" -ge 1 ] && [ "$((10#$port))" -le 65535 ]
}
if [ -n "${WORKRO_SUITE_TEST_ONLY_LEASE_SH:-}" ] && ! _suite_loopback_test_api; then
  _die 64 "WORKRO_SUITE_TEST_ONLY_LEASE_SH 仅测试用，须同时把 VM_TEST_API 设为回环测试通道（http://127.0.0.1:端口）；拒绝运行"
fi

# ---------- SSH 身份：必须显式给出密钥（建机前检查，不建无用的机器）----------
[ -n "${HOME:-}" ] || _die 30 "HOME 未设置"
SSH_KEY="${WORKRO_VM_SSH_KEY:-}"
if [ -z "$SSH_KEY" ] || [ -L "$SSH_KEY" ] || [ ! -f "$SSH_KEY" ] || [ ! -r "$SSH_KEY" ]; then
  _die 32 "需要 WORKRO_VM_SSH_KEY 指向可读的普通密钥文件（不使用默认身份）"
fi
SSH_USER="${WORKRO_VM_SSH_USER:-}"
[ -n "${WORKRO_VM_REPO:-}" ] && [ -d "${WORKRO_VM_REPO:-}" ] || _die 30 "需要 WORKRO_VM_REPO 指向本仓目录（出机判定由租机辅助脚本的仓护栏执行）"
SSH_PORT="${WORKRO_VM_SSH_PORT:-}"

# ---------- 总截止时间（启动即武装，全链路唯一时限）----------
# 跨进程比较必须用 CLOCK_MONOTONIC：macOS 上 python3.9 的 time.monotonic() 按进程起算。
_SUITE_DEADLINE=$(python3 -I -B -c 'import sys, time; print(f"{time.clock_gettime(time.CLOCK_MONOTONIC) + float(sys.argv[1]):.6f}")' "$TIMEOUT_S" 2>/dev/null) \
  || _die 32 "无法初始化总截止时间（需要可用的 python3）"

_suite_rem_secs() { # -> 打印剩余秒数，已到期返回 1
  python3 -I -B -c '
import sys, time
rem = float(sys.argv[1]) - time.clock_gettime(time.CLOCK_MONOTONIC)
if rem <= 0:
    sys.exit(1)
sys.stdout.write(f"{rem:.3f}")
' "$_SUITE_DEADLINE"
}

_SUITE_BOUNDED_PY='
import os, signal, subprocess, sys, time
ignore_signals = sys.argv[1].startswith("i")
timeout_s = float(sys.argv[1].lstrip("i"))
argv = sys.argv[2:]
if timeout_s <= 0:
    sys.exit(124)
active = None
sig_seen = 0
def _killpg(p):
    if p is None or p.poll() is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except OSError:
        pass
    end = time.monotonic() + 0.5
    while time.monotonic() < end:
        if p.poll() is not None:
            return
        time.sleep(0.02)
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        p.wait(timeout=2.0)
    except Exception:
        pass
def _on_sig(signum, _frame):
    global sig_seen
    sig_seen = signum
    _killpg(active)
    sys.exit(128 + signum)
for _s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(_s, signal.SIG_IGN if ignore_signals else _on_sig)
try:
    proc = subprocess.Popen(argv, start_new_session=True)
except OSError as exc:
    sys.stderr.write(f"suite-entry: launch failed: {exc}\n")
    sys.exit(127)
active = proc
if sig_seen:
    _killpg(proc)
    sys.exit(128 + sig_seen)
try:
    rc = proc.wait(timeout=timeout_s)
except subprocess.TimeoutExpired:
    _killpg(proc)
    sys.exit(124)
sys.exit(rc)
'

_CHILD_PID=""
_SUITE_IGNORE_SIGNALS=""   # 清理阶段设为 i：包装进程忽略 TERM/INT/HUP，删机不会被信号取消
_suite_run_bounded() { # <timeout_s> <cmd...>
  local to="$1" rc=0
  shift
  python3 -I -B -c "$_SUITE_BOUNDED_PY" "${_SUITE_IGNORE_SIGNALS}${to}" "$@" &
  _CHILD_PID=$!
  wait "$_CHILD_PID" || rc=$?
  _CHILD_PID=""
  return "$rc"
}

_suite_step_rc() { # <rc> <步骤名>：124 / 信号直接退出，其余返回
  if [ "$1" = 124 ]; then
    _die 124 "$2 超过总时限 (${TIMEOUT_S}s)"
  elif [ "$1" -gt 128 ] && [ "$1" != 255 ]; then
    exit "$1"
  fi
}

# ---------- stderr 脱敏：主机、用户、机器 id 一律替换 ----------
_SUITE_REDACT_PY='
import re, sys
data = open(sys.argv[1], "rb").read()
tokens = sorted({tok.encode() for tok in sys.argv[2:] if tok}, key=len, reverse=True)
def _choose_placeholder(toks):
    def _safe(cand):
        return not any(tok in cand or cand[:1] in tok or cand[-1:] in tok for tok in toks)
    for cand in (b"<redacted>", b"[***]", b"<***>", b"{***}", b"(***)", b"***", b"###", b"~~~"):
        if _safe(cand):
            return cand
    for b in range(0x21, 0x7F):
        ch = bytes([b])
        if not any(ch in tok for tok in toks):
            return ch * 3
    for b in range(0x21, 0x7F):
        cand = bytes([b]) * 3
        if not any(tok in cand for tok in toks):
            return cand
    return b""
placeholder = _choose_placeholder(tokens)
for tok in tokens:
    data = data.replace(tok, placeholder)
m_placeholder = b"m_" + placeholder
if any(tok in m_placeholder for tok in tokens):
    m_placeholder = placeholder
host_placeholder = b"<host>"
if any(tok in host_placeholder for tok in tokens):
    host_placeholder = placeholder
data = re.sub(rb"\bm_[A-Za-z0-9_-]+", lambda _m: m_placeholder, data)
data = re.sub(rb"\b\d{1,3}(?:\.\d{1,3}){3}\b", lambda _m: host_placeholder, data)
cap = 65536
if len(data) > cap:
    data = data[:cap] + b"\n[truncated after redaction]"
for line in data.splitlines():
    if line.strip():
        sys.stderr.buffer.write(b"suite-entry(lease): " + line + b"\n")
'
_suite_redact_file() { # <file>：辅助脚本 stderr 累积到退出时再输出，此时主机、用户、id 都已知
  [ -s "$1" ] || return 0
  python3 -I -B -c "$_SUITE_REDACT_PY" "$1" "${LEASE_VM_ID:-}" "${SSH_HOST:-}" "${LEASE_SSH_HOST:-}" "${SSH_USER:-}" "${LEASE_ACCOUNT:-}" || true
}

# ---------- 单一占位（文件锁内检查 / 回收 / 占有）----------
_SUITE_SLOT_PY='
import fcntl, os, shutil, sys, time
pool, pid, wait_s = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
os.makedirs(pool, mode=0o700, exist_ok=True)
fd = os.open(os.path.join(pool, "slot.lock"), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
end = time.monotonic() + wait_s
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except OSError:
        if time.monotonic() >= end:
            sys.exit(4)
        time.sleep(0.05)
n = 0
for name in os.listdir(pool):
    if os.path.lexists(os.path.join(pool, name, "retained")):
        n += 1
if n:
    print(n)
    sys.exit(3)
slot = os.path.join(pool, "slot")
if os.path.lexists(slot):
    try:
        with open(os.path.join(slot, "pid")) as f:
            owner = int(f.read().strip())
        os.kill(owner, 0)
        sys.exit(4)
    except ProcessLookupError:
        pass
    except (OSError, ValueError):
        sys.exit(4)
    reap = f"{slot}.reap.{os.getpid()}"
    os.rename(slot, reap)
    shutil.rmtree(reap, ignore_errors=True)
os.mkdir(slot, 0o700)
with open(os.path.join(slot, "pid"), "w") as f:
    f.write(f"{pid}\n")
'

SLOT_HELD=0
SLOT_DIR=""
MARKER=""
_slot_release() { # 仅在无 retained 标记且 pid 为本进程时删除占位
  [ "$SLOT_HELD" = 1 ] || return 0
  [ ! -e "$MARKER" ] || return 0
  [ "$(cat "$SLOT_DIR/pid" 2>/dev/null)" = "$$" ] || return 0
  rm -rf "$SLOT_DIR" 2>/dev/null || true
  SLOT_HELD=0
}

# ---------- 受时限的租约调用（子进程 source 租机辅助脚本，结果经文件带回）----------
_SUITE_LEASE_RUNNER='
set -u
exec 2>"$_SL_OUT/err"
# 操作者环境里的 VM_* 调参变量一律不进辅助脚本（如 VM_OP_DEADLINE 会把轮询切到 429 重试模式，
# VM_FREE_STAGGER_SECS=0 会取消免费档错峰）：除下列配置项外全部清掉，再只设本入口自己的值；
# 未在此设值的调参项（VM_FREE_*、VM_LEASE_POLL、VM_LOCK_TRIES、VM_MACHINE_STALE_SECS、VM_OP_POLLS）回到辅助脚本缺省。
# 用 bash 内建 compgen 列变量名：不经 sed，环境里有非 UTF-8 字节也不会中途放弃
for _v in $(compgen -v VM_); do
  case "$_v" in
    VM_STATE|VM_SHARED|VM_TIERS|VM_TEST_API|VM_TEST_KEY_DIR|VM_TEST_SECURITY_BIN) ;;
    VM_TEMPLATE|VM_SNAPSHOT|VM_VCPUS|VM_MEMMIB|VM_MAXRUN|VM_META_TASK|VM_META_EXEC|VM_META_CALL) ;;
    *) unset "$_v" ;;
  esac
done
export VM_OP_DEADLINE="$_SL_OP_DEADLINE" VM_OP_WAIT=25 VM_OP_MIN_INTERVAL=2 VM_OP_RETRIES=5 \
  VM_BACKOFF=1 VM_HTTP_TIMEOUT=30 VM_RETRIES=1 VM_DELETE_AFTER="$_SL_DELETE_AFTER"
. "$_SL_SH" || exit 30
# 被覆盖的函数必须仍由辅助脚本定义，否则说明辅助脚本已变，失败关闭
for _f in vm_call vm_mutate vm_wait_op _lease_create_cleanup; do
  declare -F "$_f" >/dev/null 2>&1 || { echo "suite-entry: 租机辅助脚本缺少被覆盖的函数 ${_f}" >&2; exit 30; }
done
# 退避标志：本次运行任何请求一旦得到 401/403/429，此后不再发送任何请求（含清理删机）
eval "_suite_vm_call_real() $(declare -f vm_call | sed 1d)"
vm_call() {
  local _r=0
  if [ -e "$_SL_BACKOFF" ]; then
    VM_CODE=""; VM_BODY=""
    echo "suite-entry: 服务端此前已要求退避（401/403/429），不再发送任何请求" >&2
    return 2
  fi
  _suite_vm_call_real "$@" || _r=$?
  case "${VM_CODE:-}" in 401|403|429) : > "$_SL_BACKOFF" ;; esac
  return "$_r"
}
# 建机操作 failed 时辅助脚本会自己删机；改为只标记失败并返回结果未知，删机统一交给入口清理（只发一次）
_lease_create_cleanup() { lease_set state failed 2>/dev/null || true; return 5; }
LEASE_ACCOUNT="$_SL_ACCOUNT"; LEASE_SLOT="$_SL_SLOT"; LEASE_DIR="$_SL_DIR"; LEASE_OWNER="$_SL_OWNER"
LEASE_SSH_HOST=""; VM_CODE=""; VM_BODY=""
# 覆盖辅助脚本的变更请求与操作轮询（不改动辅助脚本文件）：本脚本的建机、查机、删机及其轮询，
# 任何 401/403/429 立即返回、不睡眠、不再发请求；5xx 与网络错误也不重发（DELETE 绝不重发）。
vm_mutate() {
  local acct="$1" method="$2" path="$3" body="${4:-}" idem="${5:-}" confirm="${6:-}" rc=0
  [ -n "$idem" ] || idem=$(vm_uuid)
  VM_IDEM="$idem"; VM_UNKNOWN=0; VM_SENT=0; VM_AMBIG=0
  vm_call "$acct" "$method" "$path" "$body" "$idem" "$confirm" || rc=$?
  [ "$rc" = 2 ] && return 2
  case "${VM_CODE:-000}" in
    000|5[0-9][0-9]) VM_AMBIG=1; VM_UNKNOWN=1; return 6 ;;
    429) if type lease_cooldown_set >/dev/null 2>&1; then lease_cooldown_set "$acct" "${VM_RETRY_AFTER:-30}" || true; fi ;;
  esac
  return 0
}
# 操作轮询（6a9c6e8 经安全审查确认的覆盖）
if :; then
  vm_wait_op() {
    local acct="$1" op="${2:-}" st="${3:-}" mid="${4:-}"
    local waitq remain thiswait miniv round spent fails=0 maxfail bo last crc
    VM_OP_STATE=unknown
    VM_OP_MACHINE="$mid"
    VM_OP_WAITED=0
    VM_OP_LAST="${st:-}"
    case "$st" in
      succeeded|failed) VM_OP_STATE="$st"; return 0 ;;
    esac
    waitq="${VM_OP_WAIT:-25}"
    case "$waitq" in ""|*[!0-9]*) waitq=25 ;; esac
    miniv="${VM_OP_MIN_INTERVAL:-2}"
    case "$miniv" in ""|*[!0-9]*) miniv=2 ;; esac
    maxfail="${VM_OP_RETRIES:-5}"
    case "$maxfail" in ""|*[!0-9]*) maxfail=5 ;; esac
    [ "$maxfail" -ge 1 ] || maxfail=5
    last="${st:-unknown}"
    while :; do
      remain=$(python3 -I -B -c "import math,sys,time; r=float(sys.argv[1])-time.clock_gettime(time.CLOCK_MONOTONIC); print(math.ceil(r) if r>0 else 0)" "$_SL_DEADLINE" 2>/dev/null || echo 0)
      if [ "$remain" -le 0 ]; then
        : > "$_SL_OUT/deadline"
        VM_OP_STATE=unknown
        return 0
      fi
      thiswait="$waitq"
      [ "$thiswait" -le "$remain" ] || thiswait="$remain"
      round=$SECONDS
      crc=0
      vm_call "$acct" GET "/operations/${op}?wait=${thiswait}s" || crc=$?
      [ "$crc" = 2 ] && return 2
      case "${VM_CODE:-}" in
        401|403|429)
          if [ "$VM_CODE" = 429 ] && type lease_cooldown_set >/dev/null 2>&1; then
            lease_cooldown_set "$acct" "${VM_RETRY_AFTER:-30}" || true
          fi
          if type lease_free_quarantine >/dev/null 2>&1; then
            lease_free_quarantine "$acct" || true
          fi
          VM_OP_STATE=unknown
          VM_OP_LAST="http${VM_CODE}"
          return 0
          ;;
      esac
      if [ "$crc" != 0 ] || [ "${VM_CODE:-000}" = 000 ]; then
        fails=$((fails + 1))
        if [ "$fails" -ge "$maxfail" ]; then VM_OP_STATE=unknown; return 0; fi
        bo="${VM_BACKOFF:-1}"
        case "$bo" in ""|*[!0-9]*) bo=1 ;; esac
        [ "$bo" -le "$remain" ] || bo="$remain"
        [ "$bo" -gt 0 ] && sleep "$bo"
        continue
      fi
      case "${VM_CODE:-}" in
        5[0-9][0-9])
          fails=$((fails + 1))
          if [ "$fails" -ge "$maxfail" ]; then VM_OP_STATE=unknown; return 0; fi
          bo="${VM_BACKOFF:-1}"
          case "$bo" in ""|*[!0-9]*) bo=1 ;; esac
          [ "$bo" -le "$remain" ] || bo="$remain"
          [ "$bo" -gt 0 ] && sleep "$bo"
          continue
          ;;
      esac
      if [ "${VM_CODE:-}" != 200 ]; then
        VM_OP_STATE=unknown
        VM_OP_LAST="http${VM_CODE:-}"
        return 0
      fi
      fails=0
      last=$(printf "%s" "${VM_BODY:-}" | jq -r ".state // empty" 2>/dev/null || true)
      VM_OP_LAST="$last"
      if type _vm_take_machine >/dev/null 2>&1; then _vm_take_machine; fi
      case "$last" in
        succeeded|failed) VM_OP_STATE="$last"; return 0 ;;
      esac
      spent=$((SECONDS - round))
      [ "$spent" -ge 0 ] || spent=0
      if [ "$miniv" -gt "$spent" ]; then
        bo=$((miniv - spent))
        [ "$bo" -le "$remain" ] || bo="$remain"
        [ "$bo" -gt 0 ] && sleep "$bo"
      fi
    done
  }
fi
_rc=0
case "$_SL_OP" in
  acquire) lease_acquire suite-entry 0 >/dev/null || _rc=$? ;;
  create)
    lease_vm_create "$_SL_REPO" >/dev/null || _rc=$?
    # 确认未建机：被拒（2/3/4）且租约已释放或从未标记已发送；只有这种情况可以不删机就清除保留标记
    case "$_rc" in
      2|3|4)
        if [ -z "${LEASE_DIR:-}" ] || [ ! -d "$LEASE_DIR" ] || [ "$(cat "$LEASE_DIR/sent" 2>/dev/null)" != 1 ]; then
          : > "$_SL_OUT/not_created"
        fi ;;
    esac ;;
  get)
    if vm_repo_guard "$_SL_REPO" >/dev/null; then
      vm_call "$LEASE_ACCOUNT" GET "/machines/${_SL_VM_ID}" >/dev/null || _rc=$?
    else
      _rc=2
    fi ;;
  delete) vm_cleanup_guard; lease_vm_delete >/dev/null || _rc=$? ;;
  release) lease_release >/dev/null || _rc=$? ;;
  *) _rc=2 ;;
esac
_vid=""
if [ -n "${LEASE_DIR:-}" ] && [ -f "$LEASE_DIR/vm_id" ]; then _vid=$(cat "$LEASE_DIR/vm_id" 2>/dev/null || true); fi
for _v in LEASE_ACCOUNT LEASE_SLOT LEASE_DIR LEASE_OWNER LEASE_SSH_HOST VM_CODE VM_BODY; do
  eval "printf %s \"\${$_v:-}\"" > "$_SL_OUT/$_v"
done
printf %s "$_vid" > "$_SL_OUT/VM_ID"
: > "$_SL_OUT/.done"
if [ "$_rc" != 0 ] && [ -f "$_SL_OUT/deadline" ]; then _rc=124; fi
exit "$_rc"
'

LEASE_SH="${WORKRO_SUITE_TEST_ONLY_LEASE_SH:-$_SUITE_HERE/lease.sh}"
LEASE_HELD=0
CREATE_ATTEMPTED=0
LEASE_ACCOUNT=""; LEASE_SLOT=""; LEASE_DIR=""; LEASE_OWNER=""; LEASE_SSH_HOST=""
LEASE_VM_ID=""; VM_CODE=""; VM_BODY=""; SSH_HOST=""; _NOT_CREATED=0
_LOCAL_TMP=""

_lease_call() { # <timeout_s> <op>
  local to="$1" op="$2" d rc=0 v
  VM_CODE=""; VM_BODY=""
  d=$(mktemp -d "${_LOCAL_TMP}/op.XXXXXX" 2>/dev/null) || return 1
  _SL_SH="$LEASE_SH" _SL_OP="$op" _SL_OUT="$d" \
  _SL_ACCOUNT="$LEASE_ACCOUNT" _SL_SLOT="$LEASE_SLOT" _SL_DIR="$LEASE_DIR" _SL_OWNER="$LEASE_OWNER" \
  _SL_VM_ID="$LEASE_VM_ID" _SL_REPO="${WORKRO_VM_REPO:-}" _SL_DELETE_AFTER="$VM_DELETE_AFTER" \
  _SL_BACKOFF="$_LOCAL_TMP/backoff" \
  _SL_OP_DEADLINE="$(python3 -I -B -c 'import math, sys; print(max(1, math.ceil(float(sys.argv[1]))))' "$to")" \
  _SL_DEADLINE="$(python3 -I -B -c 'import sys, time; t = float(sys.argv[1]); print(time.clock_gettime(time.CLOCK_MONOTONIC) + max(t - 1.0, t / 2))' "$to")" \
    _suite_run_bounded "$to" bash -c "$_SUITE_LEASE_RUNNER" || rc=$?
  if [ -f "$d/.done" ]; then
    for v in LEASE_ACCOUNT LEASE_SLOT LEASE_DIR LEASE_OWNER LEASE_SSH_HOST VM_CODE VM_BODY; do
      eval "$v=\$(cat \"\$d/$v\" 2>/dev/null || true)"
    done
    case "$VM_CODE" in 401|403|429) : > "$_LOCAL_TMP/backoff" ;; esac
    v=$(cat "$d/VM_ID" 2>/dev/null || true)
    [ -z "$v" ] || LEASE_VM_ID="$v"
    [ ! -f "$d/not_created" ] || _NOT_CREATED=1
  fi
  cat "$d/err" >> "$_LOCAL_TMP/lease-err" 2>/dev/null || true
  rm -rf "$d" 2>/dev/null || true
  return "$rc"
}

# ---------- 清理：忽略信号，删机只尝试一次；未确认即 33 并保留标记 ----------
_cleanup() {
  local rc=$? drc=0 to
  trap '' INT TERM HUP
  _SUITE_IGNORE_SIGNALS=i
  if [ -n "$_CHILD_PID" ]; then
    kill -TERM "$_CHILD_PID" 2>/dev/null || true
    wait "$_CHILD_PID" 2>/dev/null || true
    _CHILD_PID=""
  fi
  if [ "$CREATE_ATTEMPTED" = 1 ]; then
    to=$(_num_or "${WORKRO_VM_DELETE_TIMEOUT:-}" 90)
    [ "$to" -ge 1 ] || to=90
    [ "$to" -le "$_SUITE_DELETE_TIMEOUT_MAX" ] || to="$_SUITE_DELETE_TIMEOUT_MAX"
    # 退避标志只在一处检查：子进程每次发请求前（vm_call）。已退避时删机子进程不会发出任何请求，结果必为未确认
    _lease_call "$to" delete || drc=$?
    if [ "$drc" != 0 ] && [ -e "$_LOCAL_TMP/backoff" ]; then
      _suite_redact_file "$_LOCAL_TMP/lease-err"
      echo "suite-entry: 服务端要求退避（401/403/429），本次不再发送任何请求，包括删机；机器（如已创建）留给服务端到期自动删除，占位已保留，核对后手工删除: ${SLOT_DIR}" >&2
      rm -rf "$_LOCAL_TMP" 2>/dev/null || true
      exit 33
    fi
    if [ "$drc" = 0 ]; then
      rm -f "$MARKER" 2>/dev/null || true
      _slot_release
    else
      _suite_redact_file "$_LOCAL_TMP/lease-err"
      echo "suite-entry: 删机未得到服务端确认 (helper rc=${drc}, http=${VM_CODE:-none})；VM 可能仍在运行，占位已保留，核对后手工删除: ${SLOT_DIR}" >&2
      rm -rf "$_LOCAL_TMP" 2>/dev/null || true
      exit 33
    fi
  elif [ "$LEASE_HELD" = 1 ]; then
    _lease_call 30 release || echo "suite-entry: 释放租约失败 (rc=$?)，未建机" >&2
    _slot_release
  else
    _slot_release
  fi
  if [ -n "$_LOCAL_TMP" ]; then
    _suite_redact_file "$_LOCAL_TMP/lease-err"
    rm -rf "$_LOCAL_TMP" 2>/dev/null || true
  fi
  exit "$rc"
}
trap '_cleanup' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

_LOCAL_TMP=$(mktemp -d "${TMPDIR:-/tmp}/workro-suite-local.XXXXXX" 2>/dev/null) || _die 30 "无法创建本机临时目录"
chmod 700 "$_LOCAL_TMP" 2>/dev/null || true

[ -f "$LEASE_SH" ] && [ -r "$LEASE_SH" ] || _die 30 "找不到可读的租机辅助脚本 lease.sh（只查本脚本目录）"

_da_floor=$((TIMEOUT_S + _SUITE_DELETE_AFTER_MARGIN))
_da_in="${VM_DELETE_AFTER:-}"
case "$_da_in" in ""|*[!0-9]*) _da_in="" ;; esac
[ "${#_da_in}" -le 6 ] || _da_in="$_SUITE_DELETE_AFTER_MAX"
VM_DELETE_AFTER=$(_num_or "$_da_in" "$_da_floor")
if [ "$VM_DELETE_AFTER" -lt "$_da_floor" ]; then
  [ -z "$_da_in" ] || echo "suite-entry: VM_DELETE_AFTER=${VM_DELETE_AFTER} 短于总时限加余量，已抬到 ${_da_floor}" >&2
  VM_DELETE_AFTER="$_da_floor"
fi
if [ "$VM_DELETE_AFTER" -gt "$_SUITE_DELETE_AFTER_MAX" ]; then
  echo "suite-entry: VM_DELETE_AFTER 超过服务端上限，已降到 ${_SUITE_DELETE_AFTER_MAX}" >&2
  VM_DELETE_AFTER="$_SUITE_DELETE_AFTER_MAX"
fi

_suite_cooldown_note() { # 租约失败时说明是否因账户冷却（不打印账户名）
  local f v now n=0 max=0
  now=$(date +%s)
  for f in "$_state_root"/cooldown/* "$_state_root"/quarantine/*; do
    [ -f "$f" ] || continue
    v=$(cat "$f" 2>/dev/null)
    case "$v" in ""|*[!0-9]*) continue ;; esac
    [ "$v" -gt "$now" ] || continue
    n=$((n + 1))
    [ $((v - now)) -le "$max" ] || max=$((v - now))
  done
  [ "$n" = 0 ] || echo "suite-entry: ${n} 个账户处于冷却或隔离（免费档删机后的冷却，或服务端 429/401/403 之后），最长还需 ${max} 秒" >&2
}

# ---------- 1. 占有唯一占位 ----------
# 状态目录与租机辅助脚本 _vm_state_path 同一规则：测试模式（VM_TEST_API）照单全收；
# 否则须设置 WORKRO_VM_STATE_BASE（绝对路径且不含 ..），且只接受其下不含 .. 的 VM_STATE，其余拒绝（不另开第二个占位）。
if [ -n "${VM_TEST_API:-}" ]; then
  [ -n "${VM_STATE:-}" ] || _die 30 "测试模式须设置 VM_STATE"
  _state_root="$VM_STATE"
else
  _vm_base="${WORKRO_VM_STATE_BASE:-}"
  [ -n "$_vm_base" ] || _die 30 "未设置 WORKRO_VM_STATE_BASE（VM 状态根目录），拒绝运行"
  case "$_vm_base" in
    /*) ;;
    *) _die 30 "WORKRO_VM_STATE_BASE 须为绝对路径，拒绝" ;;
  esac
  case "$_vm_base" in
    *..*) _die 30 "WORKRO_VM_STATE_BASE 含 ..，拒绝" ;;
  esac
  while [ "${_vm_base%/}" != "$_vm_base" ]; do _vm_base="${_vm_base%/}"; done
  [ -n "$_vm_base" ] || _die 30 "WORKRO_VM_STATE_BASE 不能为根目录，拒绝"
  if [ -z "${VM_STATE:-}" ]; then
    _state_root="${_vm_base}/vm"
  else
    case "$VM_STATE" in
      *..*) _die 30 "VM_STATE 含 ..，拒绝" ;;
      "$_vm_base"/*) _state_root="$VM_STATE" ;;
      *) _die 30 "VM_STATE 不在 WORKRO_VM_STATE_BASE 之下（租机辅助脚本会忽略它），拒绝使用另一个占位目录" ;;
    esac
  fi
fi
POOL_DIR="${_state_root}/suite-entry"
SLOT_DIR="${POOL_DIR}/slot"
MARKER="${SLOT_DIR}/retained"
_rem=$(_suite_rem_secs) || _die 124 "占位前已超过总时限"
_slot_rc=0
_slot_out=$(python3 -I -B -c "$_SUITE_SLOT_PY" "$POOL_DIR" "$$" "$(python3 -I -B -c 'import sys; print(min(5.0, float(sys.argv[1])))' "$_rem")") || _slot_rc=$?
case "$_slot_rc" in
  0) SLOT_HELD=1 ;;
  3) _die 30 "有 ${_slot_out} 个占位处于保留状态（上次删机未确认，VM 可能仍在运行）；核对后手工删除 ${SLOT_DIR}" ;;
  4) _die 30 "占位忙（另一次运行正在使用，或占位不完整）：${SLOT_DIR}" ;;
  *) _die 30 "占位失败 (rc=${_slot_rc})" ;;
esac

# ---------- 2. 建机前唯一一次固定等待（在总时限内）----------
_wait_s=$(_num_or "${WORKRO_VM_PRECREATE_WAIT_SECS:-}" 30)
if [ "$_wait_s" -gt 0 ]; then
  _rem=$(_suite_rem_secs) || _die 124 "等待前已超过总时限"
  _rc=0
  _suite_run_bounded "$_rem" sleep "$_wait_s" || _rc=$?
  _suite_step_rc "$_rc" "建机前等待"
  [ "$_rc" = 0 ] || _die 30 "建机前等待失败"
fi

# ---------- 3. 租约 ----------
_rem=$(_suite_rem_secs) || _die 124 "租约前已超过总时限"
_rc=0
_lease_call "$_rem" acquire || _rc=$?
_suite_step_rc "$_rc" "lease_acquire"
if [ "$_rc" != 0 ]; then
  _suite_cooldown_note
  _die 30 "lease_acquire 失败 (rc=${_rc}, http=${VM_CODE:-none})"
fi
LEASE_HELD=1
if [ -n "$LEASE_DIR" ] && [ -f "$LEASE_DIR/pid" ]; then
  printf '%s\n' "$$" > "$LEASE_DIR/pid.suite.$$" && mv -f "$LEASE_DIR/pid.suite.$$" "$LEASE_DIR/pid"
fi

# ---------- 4. 先落保留标记，再建机 ----------
# 顺序：先算剩余时限，再置 CREATE_ATTEMPTED，再写标记。标记写下之后到建机之间没有会退出的步骤；
# 此后任何结束方式都会让清理走删机（未发送时辅助脚本只释放租约并返回 0，标记随之清除）。
# 只有恰在置位与写标记之间被 SIGKILL 才会留下无用标记，属于失败关闭。
_rem=$(_suite_rem_secs) || _die 124 "建机前已超过总时限"
CREATE_ATTEMPTED=1
{ printf 'retained %s: create about to be sent; remove slot only after confirming the VM is gone\n' "$(date +%s)" > "${MARKER}.tmp" \
  && mv -f "${MARKER}.tmp" "$MARKER"; } 2>/dev/null || _die 30 "无法写入保留标记，拒绝建机"
_rc=0
_lease_call "$_rem" create || _rc=$?
if [ "$_NOT_CREATED" = 1 ]; then
  CREATE_ATTEMPTED=0
  rm -f "$MARKER" 2>/dev/null || true
  [ -n "$LEASE_DIR" ] && [ -d "$LEASE_DIR" ] || LEASE_HELD=0
  _die 30 "建机被拒或未发送，确认未建机 (rc=${_rc}, http=${VM_CODE:-none})；不重试"
fi
_suite_step_rc "$_rc" "lease_vm_create"
case "$VM_CODE" in
  401|403|429) _die 30 "建机返回 HTTP ${VM_CODE}，已停止，不再发送任何请求" ;;
esac
[ "$_rc" = 0 ] || _die 30 "lease_vm_create 失败 (rc=${_rc}, http=${VM_CODE:-none})"
case "$LEASE_VM_ID" in
  ""|-*|*[!A-Za-z0-9_-]*) _die 30 "租机辅助脚本未返回有效的机器标识" ;;
esac

# ---------- 5. 主机：只接受服务端报告的主机，绝不拿机器 id 当主机名 ----------
_SUITE_HOST_PY='
import json, sys
try:
    d = json.loads(sys.argv[1] or "{}")
except ValueError:
    sys.exit(0)
if not isinstance(d, dict):
    sys.exit(0)
s = d.get("ssh") if isinstance(d.get("ssh"), dict) else {}
vals = [d.get("sshHost"), s.get("host"), d.get("ip"), d.get("ipv4"), d.get("hostname"), d.get("host")]
host = next((v for v in vals if isinstance(v, str) and v), "")
user = next((v for v in (d.get("sshUser"), s.get("user")) if isinstance(v, str) and v), "")
port = next((str(v) for v in (d.get("sshPort"), s.get("port")) if isinstance(v, (int, str)) and str(v)), "")
print(host); print(user); print(port)
'
_suite_take_host() {
  local out
  out=$(python3 -I -B -c "$_SUITE_HOST_PY" "$VM_BODY" 2>/dev/null) || return 0
  [ -n "$SSH_HOST" ] || SSH_HOST=$(printf '%s\n' "$out" | sed -n 1p)
  [ -n "$SSH_USER" ] || SSH_USER=$(printf '%s\n' "$out" | sed -n 2p)
  [ -n "$SSH_PORT" ] || SSH_PORT=$(printf '%s\n' "$out" | sed -n 3p)
}
SSH_HOST="$LEASE_SSH_HOST"
_suite_take_host
if [ -z "$SSH_HOST" ]; then
  _rem=$(_suite_rem_secs) || _die 124 "查机前已超过总时限"
  _rc=0
  _lease_call "$_rem" get || _rc=$?
  _suite_step_rc "$_rc" "查机"
  case "$VM_CODE" in
    401|403|429) _die 30 "查机返回 HTTP ${VM_CODE}，已停止，不再发送任何请求" ;;
  esac
  [ "$_rc" != 0 ] || [ "$VM_CODE" != 200 ] || _suite_take_host
fi
[ -n "$SSH_HOST" ] || _die 32 "服务端未报告 SSH 主机"
[ "$SSH_HOST" != "$LEASE_VM_ID" ] || _die 32 "服务端报告的主机与机器标识相同，拒绝把机器标识当主机名"
_valid_name() { case "${1:-}" in ""|-*|*[!A-Za-z0-9._:-]*) return 1 ;; esac; }
_valid_name "$SSH_HOST" || _die 32 "非法远端主机名"
[ -z "$SSH_USER" ] || _valid_name "$SSH_USER" || _die 32 "非法远端 SSH 用户名"
if [ -n "$SSH_PORT" ]; then
  case "$SSH_PORT" in *[!0-9]*) _die 32 "非法远端 SSH 端口" ;; esac
  [ "${#SSH_PORT}" -le 5 ] && [ "$((10#$SSH_PORT))" -ge 1 ] && [ "$((10#$SSH_PORT))" -le 65535 ] || _die 32 "远端 SSH 端口越界"
fi
SSH_TARGET="${SSH_USER:+${SSH_USER}@}${SSH_HOST}"

# ---------- 6. 上传、解包并在隔离环境执行 ----------
_SCP_BIN="$(command -v scp 2>/dev/null || true)"
_SSH_BIN="$(command -v ssh 2>/dev/null || true)"
[ -n "$_SCP_BIN" ] && [ -x "$_SCP_BIN" ] || _die 31 "PATH 上找不到可执行的 scp"
[ -n "$_SSH_BIN" ] && [ -x "$_SSH_BIN" ] || _die 32 "PATH 上找不到可执行的 ssh"
_rand_hex() { python3 -I -B -c 'import os,sys; sys.stdout.write(os.urandom(int(sys.argv[1])).hex())' "$1"; }
_RC_TOKEN="$(_rand_hex 16)"
_REMOTE_TAR_REL="workro-suite-$(_rand_hex 8).tar"

_RUN_PY='
import atexit
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

(
    tarball_abs,
    suite_cmd,
    timeout_str,
    max_stdout_str,
    scp_bin,
    ssh_bin,
    ssh_target,
    ssh_port,
    ssh_key,
    remote_tar_rel,
    rc_token,
    max_tar_bytes_str,
    max_tar_members_str,
    max_tar_extract_str,
) = sys.argv[1:15]
redact_tokens = sorted({t.encode() for t in sys.argv[15:19] if t}, key=len, reverse=True)
max_tok = len(redact_tokens[0]) if redact_tokens else 0


def _choose_placeholder(tokens):
    def _safe(cand):
        return not any(tok in cand or cand[:1] in tok or cand[-1:] in tok for tok in tokens)
    for cand in (b"<redacted>", b"[***]", b"<***>", b"{***}", b"(***)", b"***", b"###", b"~~~"):
        if _safe(cand):
            return cand
    for b in range(0x21, 0x7F):
        ch = bytes([b])
        if not any(ch in tok for tok in tokens):
            return ch * 3
    for b in range(0x21, 0x7F):
        cand = bytes([b]) * 3
        if not any(tok in cand for tok in tokens):
            return cand
    return b""


placeholder = _choose_placeholder(redact_tokens)


def _trailing_prefix_len(buf):
    best = 0
    for tok in redact_tokens:
        limit = min(len(tok) - 1, len(buf))
        for k in range(limit, best, -1):
            if buf.endswith(tok[:k]):
                best = k
                break
    return best


def safe_cut(buf):
    """Flush point for a newline-free block: never inside a redact token.

    Returns (cut, capped). Any partial token prefix at the buffer end or token occurrence spanning
    the cut is held back whole (cut moved to its first byte). Stops the overlap walk if holding
    would exceed max_tok bytes so repeating patterns cannot grow err_buf without bound."""
    if not redact_tokens:
        return len(buf), False
    cut = len(buf) - _trailing_prefix_len(buf)
    changed = True
    while changed:
        changed = False
        for tok in redact_tokens:
            n = len(tok)
            start = buf.find(tok, max(0, cut - n + 1), min(len(buf), cut + n - 1))
            if start != -1:
                if len(buf) - start > max_tok:
                    return cut, True
                cut = start
                changed = True
    return cut, False
INFRA_CODES = {30, 31, 32, 33, 64, 124, 129, 130, 143}


def redact(data):
    for tok in redact_tokens:
        data = data.replace(tok, placeholder)
    return data

timeout_s = float(timeout_str)
max_stdout = int(max_stdout_str)
if "\x00" in suite_cmd or "\x00" in tarball_abs:
    sys.stderr.write("suite-entry: invalid NUL byte in arguments\n")
    sys.exit(32)

# Private temp dir for known_hosts and ssh HOME so operator ~/.ssh is never read or written.
tmp_root = os.environ.get("TMPDIR") or "/tmp"
ssh_priv_dir = tempfile.mkdtemp(prefix="workro-ssh-", dir=tmp_root)
os.chmod(ssh_priv_dir, 0o700)
atexit.register(shutil.rmtree, ssh_priv_dir, True)
known_hosts_path = os.path.join(ssh_priv_dir, "known_hosts")
_kh_fd = os.open(known_hosts_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
os.close(_kh_fd)

# Clean local subprocess env: never pass credential variables or SSH_AUTH_SOCK to scp/ssh.
clean_env = {
    "PATH": os.environ.get("PATH") or os.defpath,
    "HOME": ssh_priv_dir,
    "TMPDIR": tmp_root,
    "LANG": "C",
}

active_proc = None
sig_received = 0

def _kill_group(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    grace_end = time.monotonic() + 0.5
    while time.monotonic() < grace_end:
        if proc.poll() is not None:
            return
        time.sleep(0.02)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass

def _on_sig(signum, _frame):
    global sig_received
    sig_received = signum
    _kill_group(active_proc)
    shutil.rmtree(ssh_priv_dir, ignore_errors=True)
    sys.exit(128 + signum)

for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(_sig, _on_sig)

deadline = time.monotonic() + timeout_s
connect_timeout = str(max(1, min(30, int(timeout_s) if timeout_s >= 1 else 1)))

# 1) Upload tarball via scp (SSH key stays strictly on local argv)
scp_argv = [
    scp_bin,
    "-F", "/dev/null",
    "-o", "BatchMode=yes",
    "-o", "ForwardAgent=no",
    "-o", "ClearAllForwardings=yes",
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-o", "IdentitiesOnly=yes",
    "-o", "IdentityAgent=none",
    "-o", "LogLevel=ERROR",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", f"UserKnownHostsFile={known_hosts_path}",
    "-o", "GlobalKnownHostsFile=/dev/null",
    "-o", f"ConnectTimeout={connect_timeout}",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
]
if ssh_port:
    scp_argv.extend(["-P", ssh_port])
scp_argv.extend(["-i", ssh_key])
scp_argv.extend(["--", tarball_abs, f"{ssh_target}:{remote_tar_rel}"])

try:
    proc = subprocess.Popen(
        scp_argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=clean_env,
        start_new_session=True,
    )
except OSError as exc:
    sys.stderr.write(f"suite-entry: scp launch failed: {exc}\n")
    sys.exit(31)

active_proc = proc
if sig_received:
    _kill_group(proc)
    sys.exit(128 + sig_received)
scp_err_chunks = []
scp_err_bytes = 0
with selectors.DefaultSelector() as sel:
    sel.register(proc.stderr, selectors.EVENT_READ)
    err_fd = proc.stderr.fileno()
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            _kill_group(proc)
            sys.stderr.write(f"suite-entry: upload timed out after {int(timeout_s)}s\n")
            sys.exit(124)
        events = sel.select(min(0.1, rem))
        if not events:
            if proc.poll() is not None:
                break
            continue
        data = os.read(err_fd, 4096)
        if not data:
            break
        if scp_err_bytes < 16384:
            take = data[: 16384 - scp_err_bytes]
            scp_err_chunks.append(take)
            scp_err_bytes += len(take)

rem = max(0.0, deadline - time.monotonic())
try:
    scp_rc = proc.wait(timeout=rem if rem > 0 else 0.01)
except subprocess.TimeoutExpired:
    _kill_group(proc)
    sys.stderr.write(f"suite-entry: upload timed out after {int(timeout_s)}s\n")
    sys.exit(124)
finally:
    proc.stderr.close()
    active_proc = None

if scp_rc != 0:
    if scp_err_chunks:
        sys.stderr.buffer.write(redact(b"".join(scp_err_chunks)))
        sys.stderr.buffer.flush()
    sys.stderr.write(f"suite-entry: tarball upload failed (scp rc={scp_rc})\n")
    sys.exit(31)

# 2) Build remote execution script (safe untar into fresh dir, env -i with PATH/HOME/LANG/TMPDIR only)
extract_py = (
    "import os, sys, tarfile\n"
    "tar_p, dest = sys.argv[1], os.path.realpath(sys.argv[2])\n"
    "max_tar, max_cnt, max_tot = int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])\n"
    "def fail(msg):\n"
    "    sys.stderr.write(f\"suite-entry(remote): unsafe tarball: {msg}\\n\")\n"
    "    sys.exit(1)\n"
    "def in_dest(p):\n"
    "    return os.path.commonpath([dest, p]) == dest\n"
    "def has_sym_ancestor(p, syms, include_self=False):\n"
    "    cur = p if include_self else os.path.dirname(p)\n"
    "    while cur != dest and in_dest(cur):\n"
    "        if cur in syms:\n"
    "            return True\n"
    "        nxt = os.path.dirname(cur)\n"
    "        if nxt == cur:\n"
    "            break\n"
    "        cur = nxt\n"
    "    return False\n"
    "def resolve_sym(start, sym_map):\n"
    "    rel = os.path.relpath(start, dest)\n"
    "    queue = [c for c in rel.split(\"/\") if c and c != \".\"]\n"
    "    cur = dest\n"
    "    hops = 0\n"
    "    while queue:\n"
    "        comp = queue.pop(0)\n"
    "        if comp == \"..\":\n"
    "            fail(\"symlink ..\")\n"
    "        nxt = os.path.join(cur, comp)\n"
    "        if not in_dest(nxt):\n"
    "            fail(\"symlink escape\")\n"
    "        if nxt in sym_map:\n"
    "            hops += 1\n"
    "            if hops > 40:\n"
    "                fail(\"symlink loop\")\n"
    "            lnk = sym_map[nxt]\n"
    "            if not lnk or lnk.startswith(\"/\") or os.path.isabs(lnk):\n"
    "                fail(\"symlink escape\")\n"
    "            lparts = [c for c in lnk.split(\"/\") if c and c != \".\"]\n"
    "            if \"..\" in lparts:\n"
    "                fail(\"symlink ..\")\n"
    "            queue = lparts + queue\n"
    "        else:\n"
    "            cur = nxt\n"
    "    return cur\n"
    "if not hasattr(tarfile, \"data_filter\"):\n"
    "    fail(\"remote python lacks tarfile data filter (no fallback extractor)\")\n"
    "try:\n"
    "    if os.path.getsize(tar_p) > max_tar:\n"
    "        fail(\"tarball size exceeds cap\")\n"
    "    with tarfile.open(tar_p, \"r:*\") as tf:\n"
    "        members = tf.getmembers()\n"
    "        if len(members) > max_cnt:\n"
    "            fail(\"member count exceeds cap\")\n"
    "        sym_map, seen, dups, lnk_tgts = {}, set(), set(), []\n"
    "        total_bytes = 0\n"
    "        for m in members:\n"
    "            n = m.name\n"
    "            if not n or \"\\x00\" in n or n.startswith(\"/\") or os.path.isabs(n) or \"..\" in n.split(\"/\"):\n"
    "                fail(f\"bad path {n!r}\")\n"
    "            if not (m.isreg() or m.isdir() or m.issym() or m.islnk()):\n"
    "                fail(f\"disallowed member type {n!r}\")\n"
    "            if m.size < 0:\n"
    "                fail(f\"negative size {n!r}\")\n"
    "            if m.isreg():\n"
    "                total_bytes += m.size\n"
    "                if total_bytes > max_tot:\n"
    "                    fail(\"declared extract size exceeds cap\")\n"
    "            dst = os.path.normpath(os.path.join(dest, n))\n"
    "            if not in_dest(dst) or (not m.isdir() and dst == dest):\n"
    "                fail(f\"path escape {n!r}\")\n"
    "            if dst in seen:\n"
    "                dups.add(dst)\n"
    "            seen.add(dst)\n"
    "            if m.issym():\n"
    "                lnk = m.linkname\n"
    "                if not lnk or \"\\x00\" in lnk or lnk.startswith(\"/\") or os.path.isabs(lnk) or \"..\" in lnk.split(\"/\"):\n"
    "                    fail(f\"bad symlink {n!r}\")\n"
    "                tgt = os.path.normpath(os.path.join(os.path.dirname(dst), lnk))\n"
    "                if not in_dest(tgt):\n"
    "                    fail(f\"symlink escape {n!r}\")\n"
    "                sym_map[dst] = lnk\n"
    "            elif m.islnk():\n"
    "                lnk = m.linkname\n"
    "                if not lnk or \"\\x00\" in lnk or lnk.startswith(\"/\") or os.path.isabs(lnk) or \"..\" in lnk.split(\"/\"):\n"
    "                    fail(f\"bad hardlink {n!r}\")\n"
    "                tgt = os.path.normpath(os.path.join(dest, lnk))\n"
    "                if not in_dest(tgt) or tgt == dest:\n"
    "                    fail(f\"hardlink escape {n!r}\")\n"
    "                lnk_tgts.append(tgt)\n"
    "        if sym_map:\n"
    "            if set(sym_map) & dups:\n"
    "                fail(\"symlink path collision\")\n"
    "            for d in seen:\n"
    "                if has_sym_ancestor(d, sym_map, False):\n"
    "                    fail(\"symlink parent traversal\")\n"
    "            for t in lnk_tgts:\n"
    "                if has_sym_ancestor(t, sym_map, True):\n"
    "                    fail(\"hardlink via symlink\")\n"
    "            for p in sym_map:\n"
    "                if not in_dest(resolve_sym(p, sym_map)):\n"
    "                    fail(\"symlink chain escape\")\n"
    "        tf.extractall(dest, members=members, filter=\"data\")\n"
    "        for p in sym_map:\n"
    "            if not in_dest(os.path.realpath(p)):\n"
    "                fail(\"symlink chain escape\")\n"
    "except (tarfile.TarError, OSError) as exc:\n"
    "    fail(str(exc))\n"
)
q_tar = shlex.quote(remote_tar_rel)
q_tok = shlex.quote(rc_token)
q_cmd = shlex.quote(suite_cmd)
q_extract = shlex.quote(extract_py)
q_max_tar = shlex.quote(str(int(max_tar_bytes_str)))
q_max_cnt = shlex.quote(str(int(max_tar_members_str)))
q_max_tot = shlex.quote(str(int(max_tar_extract_str)))

remote_script = (
    "set -u\n"
    f"_tar_rel={q_tar}\n"
    f"_tok={q_tok}\n"
    f"_cmd={q_cmd}\n"
    "_tar_abs=\"$PWD/$_tar_rel\"\n"
    "_root=\"\"\n"
    "_clean() {\n"
    "  rm -f \"$_tar_abs\" 2>/dev/null || true\n"
    "  if [ -n \"$_root\" ] && [ -d \"$_root\" ]; then\n"
    "    rm -rf \"$_root\" 2>/dev/null || true\n"
    "  fi\n"
    "}\n"
    "trap \"_clean\" EXIT\n"
    "trap \"exit 130\" INT\n"
    "trap \"exit 143\" TERM\n"
    "trap \"exit 129\" HUP\n"
    "if [ ! -f \"$_tar_abs\" ] || [ ! -r \"$_tar_abs\" ]; then\n"
    "  printf \"suite-entry(remote): uploaded tarball missing\\n\" >&2\n"
    "  exit 32\n"
    "fi\n"
    "_base=\"${TMPDIR:-/tmp}\"\n"
    "_root=$(mktemp -d \"${_base%/}/workro-suite.XXXXXX\") || exit 32\n"
    "mkdir -p \"$_root/work\" \"$_root/home\" \"$_root/tmp\" || exit 32\n"
    f"python3 -I -B -c {q_extract} \"$_tar_abs\" \"$_root/work\" {q_max_tar} {q_max_cnt} {q_max_tot} || exit 32\n"
    "rm -f \"$_tar_abs\" 2>/dev/null || true\n"
    "cd \"$_root/work\" || exit 32\n"
    "_safe_path=\"${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}\"\n"
    "_suite_rc=0\n"
    "(\n"
    "  env -i \\\n"
    "    \"PATH=$_safe_path\" \\\n"
    "    \"HOME=$_root/home\" \\\n"
    "    \"LANG=C\" \\\n"
    "    \"TMPDIR=$_root/tmp\" \\\n"
    "    /bin/sh -c \"$_cmd\"\n"
    ") 2>&1 || _suite_rc=$?\n"
    "printf \"__WORKRO_SUITE_RC_%s=%d__\\n\" \"$_tok\" \"$_suite_rc\" >&2\n"
    "exit \"$_suite_rc\"\n"
)

ssh_argv = [
    ssh_bin,
    "-F", "/dev/null",
    "-n",
    "-T",
    "-o", "BatchMode=yes",
    "-o", "ForwardAgent=no",
    "-o", "ClearAllForwardings=yes",
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-o", "IdentitiesOnly=yes",
    "-o", "IdentityAgent=none",
    "-o", "LogLevel=ERROR",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", f"UserKnownHostsFile={known_hosts_path}",
    "-o", "GlobalKnownHostsFile=/dev/null",
    "-o", f"ConnectTimeout={connect_timeout}",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
]
if ssh_port:
    ssh_argv.extend(["-p", ssh_port])
ssh_argv.extend(["-i", ssh_key])
ssh_argv.extend(["--", ssh_target, remote_script])

if deadline - time.monotonic() <= 0:
    sys.stderr.write(f"suite-entry: timed out before remote run ({int(timeout_s)}s)\n")
    sys.exit(124)

try:
    proc = subprocess.Popen(
        ssh_argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=clean_env,
        start_new_session=True,
    )
except OSError as exc:
    sys.stderr.write(f"suite-entry: ssh launch failed: {exc}\n")
    sys.exit(32)

active_proc = proc
if sig_received:
    _kill_group(proc)
    sys.exit(128 + sig_received)
stdout_written = 0
stderr_forwarded = 0
stderr_cap = 65536
err_buf = b""
sentinel_re = re.compile(rb"^__WORKRO_SUITE_RC_" + rc_token.encode("ascii") + rb"=([0-9]{1,3})__$")
sentinel_values = []

def _write_stderr(data):
    global stderr_forwarded
    if data and stderr_forwarded < stderr_cap:
        take = data[: stderr_cap - stderr_forwarded]
        sys.stderr.buffer.write(take)
        sys.stderr.buffer.flush()
        stderr_forwarded += len(take)


def _flush_capped(buf):
    raw_keep = _trailing_prefix_len(buf)
    if not raw_keep:
        redacted = redact(buf)
        keep = _trailing_prefix_len(redacted)
        _write_stderr(redacted[: len(redacted) - keep])
        return redacted[len(redacted) - keep :]
    head = buf[: len(buf) - raw_keep]
    tail = buf[len(buf) - raw_keep :]
    redacted_head = redact(head)
    hkeep = _trailing_prefix_len(redacted_head)
    if not hkeep:
        _write_stderr(redacted_head)
        return tail
    joined = redacted_head[len(redacted_head) - hkeep :] + tail
    tail_max = max((len(tok) for tok in redact_tokens if len(tok) > raw_keep and tok.startswith(tail)), default=0)
    span_max = 0
    span_start = hkeep
    for tok in redact_tokens:
        n = len(tok)
        start = joined.find(tok, max(0, hkeep - n + 1), min(len(joined), hkeep + n - 1))
        if start != -1:
            if n > span_max:
                span_max = n
            if start < span_start:
                span_start = start
    if span_max == 0:
        _write_stderr(redacted_head)
        return tail
    if span_max < tail_max:
        _write_stderr(redacted_head[: len(redacted_head) - hkeep + span_start] + placeholder)
        return tail
    redacted = redact(redacted_head + tail)
    keep = _trailing_prefix_len(redacted)
    _write_stderr(redacted[: len(redacted) - keep])
    return redacted[len(redacted) - keep :]


def _handle_err_line(raw_line):
    stripped = raw_line.rstrip(b"\r\n")
    m = sentinel_re.match(stripped)
    if m:
        sentinel_values.append(int(m.group(1)))
        return
    if stderr_forwarded < stderr_cap:
        _write_stderr(redact(raw_line))

with selectors.DefaultSelector() as sel:
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    open_streams = 2
    while open_streams > 0:
        rem = deadline - time.monotonic()
        if rem <= 0:
            _kill_group(proc)
            sys.stderr.write(f"suite-entry: suite timed out after {int(timeout_s)}s\n")
            sys.exit(124)
        events = sel.select(min(0.1, rem))
        if not events:
            continue
        for key, _ in events:
            fd = key.fileobj.fileno()
            data = os.read(fd, 8192)
            if not data:
                sel.unregister(key.fileobj)
                open_streams -= 1
                continue
            if key.data == "out":
                if stdout_written < max_stdout:
                    take = data[: max_stdout - stdout_written]
                    sys.stdout.buffer.write(take)
                    sys.stdout.buffer.flush()
                    stdout_written += len(take)
            else:
                err_buf += data
                while b"\n" in err_buf:
                    line, err_buf = err_buf.split(b"\n", 1)
                    _handle_err_line(line + b"\n")
                if len(err_buf) > 8192:
                    # 无换行的长块：切点落在任何脱敏标记内（含末尾的不完整前缀）时退到该标记首字节；
                    # 若重叠回退超出 max_tok 则原地脱敏并只保留小于 max_tok 的最长真前缀后缀，防止缓冲无上限增长
                    cut, capped = safe_cut(err_buf)
                    if capped:
                        err_buf = _flush_capped(err_buf)
                    elif cut > 0:
                        _handle_err_line(err_buf[:cut])
                        err_buf = err_buf[cut:]

if err_buf:
    _handle_err_line(err_buf)
    err_buf = b""

rem = max(0.0, deadline - time.monotonic())
try:
    ssh_rc = proc.wait(timeout=rem if rem > 0 else 0.01)
except subprocess.TimeoutExpired:
    _kill_group(proc)
    sys.stderr.write(f"suite-entry: suite timed out after {int(timeout_s)}s\n")
    sys.exit(124)
finally:
    proc.stdout.close()
    proc.stderr.close()
    active_proc = None

# Never exit 0 unless the suite explicitly exited 0 on the VM AND ssh exited 0.
if len(sentinel_values) == 1:
    suite_rc = sentinel_values[0]
    if suite_rc == 0:
        if ssh_rc == 0:
            sys.exit(0)
        sys.stderr.write(f"suite-entry: ssh exited non-zero ({ssh_rc}) after suite rc=0\n")
        sys.exit(32)
    if suite_rc in INFRA_CODES:
        sys.stderr.write(f"suite-entry: suite exited {suite_rc}, which equals an infrastructure code; reported as 32\n")
        sys.exit(32)
    if 1 <= suite_rc <= 255:
        sys.exit(suite_rc)

sys.stderr.write(f"suite-entry: remote run setup or ssh failed (ssh_rc={ssh_rc})\n")
sys.exit(32)
'

_rem=$(_suite_rem_secs) || _die 124 "上传与执行前已超过总时限 (${TIMEOUT_S}s)"
_run_rc=0
python3 -I -B -c "$_RUN_PY" \
  "$TARBALL_ABS" "$SUITE_CMD" "$_rem" "$_SUITE_MAX_STDOUT_BYTES" \
  "$_SCP_BIN" "$_SSH_BIN" "$SSH_TARGET" "$SSH_PORT" "$SSH_KEY" \
  "$_REMOTE_TAR_REL" "$_RC_TOKEN" \
  "$_SUITE_MAX_TAR_BYTES" "$_SUITE_MAX_TAR_MEMBERS" "$_SUITE_MAX_TAR_EXTRACT_BYTES" \
  "$SSH_HOST" "$SSH_USER" "$LEASE_VM_ID" "$LEASE_ACCOUNT" &
_CHILD_PID=$!
wait "$_CHILD_PID" || _run_rc=$?
_CHILD_PID=""
exit "$_run_rc"
