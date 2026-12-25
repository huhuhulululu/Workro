#!/bin/bash
# cloud/cursor-dispatch.sh — 向 Cursor 云端代理（Background Agents API v0）派发有界实现任务
#
# 用法：
#   bash scripts/cloud/cursor-dispatch.sh --repo <owner/name> --task <任务 id> --prompt-file <文件> \
#        --model <模型 id> [--base <基线分支>] [--purpose <一句话>] [--environment <环境名>] [--refs-dir <目录>] [--dry-run] \
#        [--no-tail --no-tail-reason <不少于 8 个字符的理由>]
#
# 退出码：
#   0  成功（stdout 末行 agent=<id> branch=workro/<任务 id> url=<页面地址>）
#   2  环境错误（密钥文件缺失 / 过短 / 是符号链接 / 非普通文件 / 属主非当前用户 / 权限非 0600、缺 python3、引用快照失败、API 基址不合规、
#      缺密钥形态扫描源或其不命中已知样例、扫描命令出错）
#   3  额度 / 计费类拒绝（不要去开按量计费，换模型或改用 Claude 云端）；也含发请求前的余量预检
#      （fleet/capacity.sh select block --require cursor --model <实际模型> 判该模型的窗口低于阈值或暂停，ADR-037）。
#      余量读不到时 capacity 退出码 4：本脚本不拒绝，标准错误告警预检是盲的后照常派发。
#   4  认证失败（HTTP 401 / 403）
#   5  其他 HTTP 非 2xx（含重定向，重定向不跟随）
#   6  返回不是 JSON
#   7  返回缺代理 id（或 id 字符集不合格，或任一成功字段含本机密钥原文 / 其 Basic 编码）
#   8  限流（HTTP 429，稍后重试）
#   9  网络错误（连接失败、中断、状态行异常等一切 HTTP 层异常）
#   10 未启动代理：发请求前 git ls-remote 共三次仍失败（stdout 空；stderr 仅一行说明无法读取引用、未发请求、未启动代理，
#      不含远端地址与 git 输出），或供应方明确拒绝（HTTP 400-499 非 408/409/425/429，完整 JSON 对象且不含代理 id；
#      stderr 保留原有分类行：额度 / 认证 / 其他、HTTP 状态码与错误码）
#   64 用法或参数校验错（模型不在允许名单、值含空白或控制字符、任务书为空 / 过大 / 含控制字符或行分隔符 /
#      方向控制符、缺真实样本声明或声明不合法、共用结尾文件缺失或为空或不是 UTF-8、--no-tail 未给足理由）
#   65 任务书、--purpose 或 --no-tail-reason 命中密钥形态，或含本机密钥原文 / 其 Basic 编码（dry-run 同样检查）
#   66 出机门拒绝（scripts/lib/egress-gate.sh，ADR-046）：仓库命中 repo-policy.json 的 local_only、不在 cloud-lane.md「上云指派」表、
#      策略异常或读不到、清单 / 门脚本读不到、判定的仓库与派发的仓库不一致。先于一切对外动作；--dry-run 报一行 egress-gate: 判定后同样以 66 拒绝
# 校验全部发生在发请求之前。任务书与共用结尾只当数据读入，不经 shell 求值。
# --dry-run 在标准输出只打印请求体（不含认证；prompt.text 是最终要发送的全文），在标准错误打印一行
# dispatch-record（是否附加了共用结尾、结尾文件 SHA-256、真实样本声明原文）。不发请求、不登记、不写快照。
# 正式派发成功时同样把这一行打到标准错误；登记器带 dispatch 事件与 model / machine / base 具名参数。
#
# 本脚本不读取任何用于替换行为的环境变量：下面 C_ 开头的常量就是全部配置。
# 测试通过「测试副本」（tests/fixtures/cloud/mk-test-copy.sh 做确定性文本替换）改这些常量，生产文件里没有任何测试开关。
# 仍受环境影响的只有 WORKRO_CONSOLE_STATE_DIR（控制台登记状态目录，未设则跳过登记）、WORKRO_CURSOR_API_KEY_FILE（密钥文件路径，未设失败关闭）、WORKRO_REPO_POLICY、WORKRO_CLOUD_LANE_FILE、WORKRO_POLICY_REQUIRED、HOME、PATH（命令查找）、TMPDIR（临时目录位置）等项。
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
# 共用结尾与脚本同目录（物理路径）：仓内与部署地都是该目录下的 prompt-tail.md
TAIL_DIR="$(cd "$(dirname "$0")" && pwd -P)" || exit 2
TAIL_FILE="${TAIL_DIR}/prompt-tail.md"

C_API_BASE="https://api.cursor.com"
C_API_SCHEME="https"
C_API_HOST="api.cursor.com"
C_PY="python3"
C_GIT="git"
C_GREP="grep"
C_REGISTRAR="${HERE}/../console/cloud-task-register.sh"
C_CAPACITY="${HERE}/../fleet/capacity.sh"
# 密钥形态正则（内置定义，不再依赖外部 vmrun.sh）；前缀前须为行首或非字母数字下划线连字符
_C_SECRET_LB='(^|[^[:alnum:]_-])'
_C_SECRET_RE="${_C_SECRET_LB}sk-[A-Za-z0-9_-]{20,}|${_C_SECRET_LB}ibk_[A-Za-z0-9_-]{16,}|${_C_SECRET_LB}gh[pousr]_[A-Za-z0-9]{30,}|${_C_SECRET_LB}github_pat_[A-Za-z0-9_]{20,}|${_C_SECRET_LB}AKIA[0-9A-Z]{16}|${_C_SECRET_LB}xox[baprs]-[A-Za-z0-9-]{10,}|${_C_SECRET_LB}sk_(live|test)_[A-Za-z0-9]{10,}|${_C_SECRET_LB}AIza[0-9A-Za-z_-]{35}|${_C_SECRET_LB}eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|${_C_SECRET_LB}_authToken[[:space:]]*=|${_C_SECRET_LB}[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd][[:space:]]*=[[:space:]]*[^[:space:]]|${_C_SECRET_LB}-----BEGIN [A-Z ]*PRIVATE KEY-----"
C_REMOTE_PREFIX="https://github.com/"
C_KEY_FILE="${WORKRO_CURSOR_API_KEY_FILE:-}"
unset WORKRO_CURSOR_API_KEY_FILE
C_CONSOLE_STATE="${WORKRO_CONSOLE_STATE_DIR:-}"
C_EGRESS_GATE="${HERE}/../lib/egress-gate.sh"
C_REPO_POLICY="${WORKRO_REPO_POLICY:-}"
C_CLOUD_LANE="${WORKRO_CLOUD_LANE_FILE:-}"
# 策略文件里必须存在的条目（防策略被清空或被删条目；条目的 local_only 可以是 true 或 false，与 repo-policy.json 同步维护）
C_POLICY_REQUIRED="${WORKRO_POLICY_REQUIRED:-}"

# 允许的模型：只许 Cursor 自家 composer 系与 Grok 系；其余第三方模型会触发按量计费（用户明令禁止）
ALLOWED_MODEL_RE='^(composer|grok)-[0-9][A-Za-z0-9._-]*$'
MAX_PROMPT_BYTES=60000
MAX_TASK_LEN=48
MAX_ENVIRONMENT_LEN=64

die() { local rc="$1"; shift; printf '%s\n' "$*" >&2; exit "$rc"; }
usage() { sed -n '2,/^set -u$/p' "$0" | sed '$d' >&2; exit 64; }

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

cloud_task_register() {
  if [ -z "${C_CONSOLE_STATE}" ]; then
    printf 'WARN: 未设置 WORKRO_CONSOLE_STATE_DIR，跳过控制台登记\n' >&2
    return 0
  fi
  CONSOLE_STATE="${C_CONSOLE_STATE}" /bin/bash "${C_REGISTRAR}" "$@" >/dev/null 2>&1 \
    || printf 'WARN: 控制台登记失败（登记器 %s），派发已成功\n' "${C_REGISTRAR##*/}" >&2
}

# 每次真实启动经登记器登记：同分支已有派发则带 --event redispatch，由登记器同锁原子判重落盘
cloud_task_register_launch() {
  if [ -z "${C_CONSOLE_STATE}" ]; then
    printf 'WARN: 未设置 WORKRO_CONSOLE_STATE_DIR，跳过控制台登记\n' >&2
    return 0
  fi
  local reg="${C_CONSOLE_STATE}/cloud-tasks.jsonl" ev="dispatch" reg_base=""
  if [ -f "$reg" ] && "${C_PY}" -I -B - "$reg" cursor "${REPO}" "${BRANCH}" <<'PY' >/dev/null 2>&1
import json, sys
path, kind, repo, branch = sys.argv[1:5]
with open(path, encoding="utf-8", errors="replace") as f:
    for line in f:
        s = line.strip()
        if not s:
            continue
        try:
            o = json.loads(s)
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("kind") == kind and o.get("repo") == repo and o.get("branch") == branch and (o.get("event") or "dispatch") in ("dispatch", "redispatch"):
            sys.exit(0)
sys.exit(1)
PY
  then
    ev="redispatch"
  fi
  local REG_ARGS=(--event "${ev}" --model "${MODEL}" --machine "Cursor 云端")
  if reg_base="$(register_default_base)"; then
    REG_ARGS+=(--base "${reg_base}")
  fi
  cloud_task_register cursor "${AID}" "${REPO}" "${BRANCH}" "${PURPOSE}" "${REG_ARGS[@]}"
}

REPO=""; TASK=""; PROMPT_FILE=""; MODEL=""; BASE=""; PURPOSE=""; ENVIRONMENT=""; ENVIRONMENT_SET=0; REFS_DIR=".claude-state/cloud"; DRY=0
NO_TAIL=0; NO_TAIL_REASON=""
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) [ $# -ge 2 ] || usage; REPO="$2"; shift 2 ;;
    --task) [ $# -ge 2 ] || usage; TASK="$2"; shift 2 ;;
    --prompt-file) [ $# -ge 2 ] || usage; PROMPT_FILE="$2"; shift 2 ;;
    --model) [ $# -ge 2 ] || usage; MODEL="$2"; shift 2 ;;
    --base) [ $# -ge 2 ] || usage; BASE="$2"; shift 2 ;;
    --purpose) [ $# -ge 2 ] || usage; PURPOSE="$2"; shift 2 ;;
    --environment) [ $# -ge 2 ] || usage; ENVIRONMENT="$2"; ENVIRONMENT_SET=1; shift 2 ;;
    --refs-dir) [ $# -ge 2 ] || usage; REFS_DIR="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --no-tail) NO_TAIL=1; shift ;;
    --no-tail-reason) [ $# -ge 2 ] || usage; NO_TAIL_REASON="$2"; shift 2 ;;
    -h|--help) usage ;;
    *) usage ;;
  esac
done

# ---- 1 参数校验（全部在发请求之前；整串匹配，bash =~ 的 ^$ 锚整个字符串，不按行）----
[ -n "${REPO}" ] && [ -n "${TASK}" ] && [ -n "${PROMPT_FILE}" ] && [ -n "${MODEL}" ] \
  || die 64 "缺参数：--repo / --task / --prompt-file / --model 都必填（模型必须显式指定，不用默认）"
no_ws_ctrl() {
  case "$1" in
    *[[:space:]]*|*[[:cntrl:]]*) return 1 ;;
  esac
  return 0
}
for v in "${REPO}" "${TASK}" "${MODEL}" "${BASE}" "${ENVIRONMENT}"; do
  no_ws_ctrl "${v}" || die 64 "参数值含空白或控制字符，已拒绝"
done
RE_REPO='^[A-Za-z0-9_][A-Za-z0-9._-]*/[A-Za-z0-9_][A-Za-z0-9._-]*$'
RE_TASK='^[a-z0-9][a-z0-9-]*$'
RE_MODEL_CHARS='^[A-Za-z0-9][A-Za-z0-9._-]*$'
RE_BASE='^[A-Za-z0-9][A-Za-z0-9._/-]*$'
RE_ENVIRONMENT='^[A-Za-z0-9_][A-Za-z0-9._-]*$'
[[ "${REPO}" =~ ${RE_REPO} ]] || die 64 "仓库名不合法：须为 owner/name，两段都不得以点或连字符开头"
[[ "${TASK}" =~ ${RE_TASK} ]] || die 64 "任务 id 只允许小写字母、数字、连字符，且不得以连字符开头"
[ "${#TASK}" -le "${MAX_TASK_LEN}" ] || die 64 "任务 id 过长（上限 ${MAX_TASK_LEN}）"
[[ "${MODEL}" =~ ${RE_MODEL_CHARS} ]] || die 64 "模型 id 不合法"
# Grok 系禁用 fast 变体（用户 2026-11-19 指示）：v0 发起接口以字符串 id 指定模型、无变体参数，
# 故在整串合法之后按字样拒绝（不区分大小写，如 grok-4.7-fast、grok-4.7-high-fast）；脚本不提供任何打开 fast 的选项
MODEL_LC=$(printf '%s' "${MODEL}" | tr '[:upper:]' '[:lower:]')
case "${MODEL_LC}" in
  grok*fast*|fast*grok*) die 64 "模型「${MODEL}」是 Grok 的 fast 变体，禁止使用（用户 2026-11-19 指示，只用非 fast 型号）" ;;
esac
[[ "${MODEL}" =~ ${ALLOWED_MODEL_RE} ]] \
  || die 64 "模型「${MODEL}」不在允许名单：只允许 composer 系与 Grok 系；其他第三方模型会触发按量计费，禁止使用"
if [ -n "${BASE}" ]; then
  [[ "${BASE}" =~ ${RE_BASE} ]] && case "${BASE}" in *..*) false ;; *) true ;; esac \
    || die 64 "基线分支名不合法"
fi
if [ "${ENVIRONMENT_SET}" = 1 ]; then
  valid_env_chars() { local LC_ALL=C; [[ "$1" =~ ${RE_ENVIRONMENT} ]]; }
  valid_env_chars "${ENVIRONMENT}" && [ "${#ENVIRONMENT}" -le "${MAX_ENVIRONMENT_LEN}" ] \
    && case "${ENVIRONMENT}" in *..*) false ;; *) true ;; esac \
    || die 64 "环境名不合法"
fi
[ -n "${PURPOSE}" ] || PURPOSE="cursor-dispatch ${TASK}"
BRANCH="workro/${TASK}"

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

# ---- 2 私有临时目录与退出清理（INT / TERM / HUP 同样清理并以非 0 退出）----
CHILD=""
TMP=$(mktemp -d "${TMPDIR:-/tmp}/cursor-dispatch.XXXXXX") || die 2 "无法创建临时目录"
cleanup() {
  [ -n "${CHILD}" ] && kill "${CHILD}" 2>/dev/null
  rm -rf "${TMP}"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

read -r -d '' PYCODE <<'EOT'
import base64, errno, hashlib, http.client, json, os, re, stat, sys, urllib.error, urllib.parse, urllib.request

E = os.environ
tmp = E.get("_CD_TMP", "")
AID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
BAD_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f  ‪-‮⁦-⁩]")
BAD_CHARS_ANY = re.compile("[\x00-\x1f\x7f  ‪-‮⁦-⁩]")


def fail(rc, msg):
    sys.stderr.write(msg + "\n")
    sys.exit(rc)


def read_key(strict):
    path = E.get("_CD_KEY_FILE", "").strip()
    if not path:
        fail(2, "未设置 WORKRO_CURSOR_API_KEY_FILE（须由运维配置指定密钥文件路径），失败关闭")
    try:
        st0 = os.lstat(path)
    except FileNotFoundError:
        if strict:
            fail(2, "密钥文件缺失或不可读，无法派发")
        return None
    except OSError:
        fail(2, "密钥文件无法检查权限或不可访问，失败关闭")
    uid = os.getuid()
    if (
        stat.S_ISLNK(st0.st_mode)
        or not stat.S_ISREG(st0.st_mode)
        or st0.st_uid != uid
        or stat.S_IMODE(st0.st_mode) != 0o600
    ):
        fail(2, "密钥文件须为当前用户拥有的 0600 普通文件，拒绝符号链接、非普通文件或非 0600 权限")
    key = ""
    fd = -1
    bad_meta = False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != uid
            or stat.S_IMODE(st.st_mode) != 0o600
            or st.st_ino != st0.st_ino
            or st.st_dev != st0.st_dev
        ):
            bad_meta = True
            raise OSError("bad_mode_or_owner")
        with os.fdopen(fd, encoding="utf-8") as f:
            fd = -1
            key = f.read().strip()
        st2 = os.lstat(path)
        if (
            stat.S_ISLNK(st2.st_mode)
            or not stat.S_ISREG(st2.st_mode)
            or st2.st_uid != uid
            or stat.S_IMODE(st2.st_mode) != 0o600
            or st2.st_ino != st.st_ino
            or st2.st_dev != st.st_dev
        ):
            bad_meta = True
            key = ""
            raise OSError("changed_during_read")
    except OSError as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if exc.errno == errno.ELOOP:
            bad_meta = True
        key = ""
    except UnicodeDecodeError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        key = ""
    if bad_meta:
        fail(2, "密钥文件须为当前用户拥有的 0600 普通文件，拒绝符号链接、非普通文件或非 0600 权限")
    if len(key) < 8:
        if strict:
            fail(2, "密钥文件过短或不可读，无法派发")
        return None
    return key


SAMPLE_PREFIX = "真实样本："
SAMPLE_NA = "不涉及"
TAIL_MARK = "通用要求："
SAMPLE_PUNCT = set("（）()。．.、，,：:；;！!？?「」\"'“”‘’—-·…")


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
    # 「不涉及」后面只剩空白或标点，算没有理由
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
    # 返回 (status, text, sha256)。status 为 ok / missing / empty / badutf8。按字节取校验值。
    path = E.get("_CD_TAIL_FILE", "")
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


def handwritten_generic(text):
    for line in text.split("\n"):
        if line.lstrip().startswith(TAIL_MARK):
            return True
    return False


def join_tail(text, tail):
    # 任务书与结尾之间恰好空一行；结尾原文不改
    return text.rstrip("\n") + "\n\n" + tail


def check():
    # 任务书只读这一次：全部检查在内存里完成，通过后才写私有副本；之后一切操作都用副本。
    # 任务书与共用结尾都只当 UTF-8 文本，不经 shell 求值。
    maxb = int(E["_CD_MAXBYTES"])
    try:
        with open(E["_CD_PROMPT_FILE"], "rb") as f:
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
    tail_path = E.get("_CD_TAIL_FILE", "")
    if status == "missing":
        fail(64, "共用结尾文件不存在或不可读：%s（须与脚本同目录，文件名 prompt-tail.md），已拒绝派发" % tail_path)
    if status == "empty":
        fail(64, "共用结尾文件为空：%s（须与脚本同目录，文件名 prompt-tail.md），已拒绝派发" % tail_path)
    if status != "ok":
        fail(64, "共用结尾文件不是合法 UTF-8：%s（须与脚本同目录，文件名 prompt-tail.md），已拒绝派发" % tail_path)
    if BAD_CHARS.search(tail_text):
        fail(64, "共用结尾文件含 NUL、其他控制字符、行分隔符或方向控制符（制表与换行除外），已拒绝派发")
    no_tail = E.get("_CD_NO_TAIL") == "1"
    reason = E.get("_CD_NO_TAIL_REASON", "")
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
    purpose = BAD_CHARS_ANY.sub("", E["_CD_PURPOSE"])[:200]
    if not purpose.strip():
        purpose = "cursor-dispatch"
    env_name = E.get("_CD_ENVIRONMENT", "")
    key = read_key(E["_CD_STRICT"] == "1")
    blobs = tuple(x for x in (text, purpose, reason, env_name) if x)
    if key is None:
        sys.stderr.write("NOTE: 未能读取密钥文件，已跳过本机密钥比对（试跑模式）\n")
    else:
        b64 = base64.b64encode((key + ":").encode()).decode("ascii")
        for blob in blobs:
            if key in blob or b64 in blob:
                fail(65, "任务书或 purpose 含本机密钥原文或其 Basic 编码，已拒绝")
    if warn:
        sys.stderr.write("任务书里另有一段手写的通用要求\n")
    os.umask(0o077)
    with open(os.path.join(tmp, "prompt.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    with open(os.path.join(tmp, "purpose.txt"), "w", encoding="utf-8") as f:
        f.write(purpose)
    if reason:
        with open(os.path.join(tmp, "reason.txt"), "w", encoding="utf-8") as f:
            f.write(reason)
    if env_name:
        with open(os.path.join(tmp, "environment.txt"), "w", encoding="utf-8") as f:
            f.write(env_name)
    rec = {"tail_appended": appended, "tail_sha256": tail_sha, "sample": sample_line}
    if no_tail:
        rec["no_tail_reason"] = reason
    with open(os.path.join(tmp, "dispatch-record.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


def validate_api():
    base = E["_CD_API"]
    if BAD_CHARS_ANY.search(base) or re.search(r"\s", base):
        fail(2, "API 基址不合规")
    u = urllib.parse.urlparse(base)
    try:
        u.port
    except ValueError:
        fail(2, "API 基址不合规")
    if (u.scheme != E["_CD_SCHEME"] or u.hostname != E["_CD_HOST"] or u.username is not None
            or u.password is not None or "@" in u.netloc or u.path not in ("", "/")
            or u.query or u.fragment):
        fail(2, "API 基址不合规（协议、主机或用户信息不符）")


def build():
    validate_api()
    with open(os.path.join(tmp, "prompt.txt"), encoding="utf-8") as f:
        text = f.read()
    text = E["_CD_PREAMBLE"] + "\n\n---\n\n" + text
    env_name = E.get("_CD_ENVIRONMENT", "")
    base_ref = E.get("_CD_BASE", "")
    task_id = E["_CD_TASK"]
    if env_name and E["_CD_NO_TAIL"] != "1":
        if base_ref:
            env_line = (
                "【云端环境基线约束】在执行任何其他步骤前，先从 origin 拉取基线提交 %s，"
                "并严格从该提交创建任务分支 workro/%s（如 git fetch origin %s && git checkout -B workro/%s FETCH_HEAD）。"
                % (base_ref, task_id, base_ref, task_id)
            )
        else:
            env_line = (
                "【云端环境基线约束】在执行任何其他步骤前，先从 origin 拉取默认分支最新提交，"
                "并严格从默认分支创建任务分支 workro/%s。" % task_id
            )
        text = env_line + "\n\n" + text
    if env_name:
        source = {"environmentName": env_name}
    else:
        source = {"repository": "https://github.com/" + E["_CD_REPO"]}
        if base_ref:
            source["ref"] = base_ref
    body = {
        "prompt": {"text": text},
        "model": E["_CD_MODEL"],
        "source": source,
        "target": {"branchName": "workro/" + task_id, "autoCreatePr": False},
    }
    out = json.dumps(body, ensure_ascii=False)
    with open(os.path.join(tmp, "body.json"), "w", encoding="utf-8") as f:
        f.write(out)
    import datetime
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    with open(os.path.join(tmp, "snapname"), "w", encoding="utf-8") as f:
        f.write("refs-before-%s-%s-%d.txt" % (E["_CD_TASK"], stamp, os.getpid()))
    if E["_CD_DRY"] == "1":
        sys.stdout.write(out + "\n")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


QUOTA_WORDS = ("usage", "quota", "billing", "spend", "payment", "credit", "on-demand", "ondemand", "limit_exceeded")


def echoes_secret(obj, key, b64):
    # 成功字段里的密钥原文或 Basic 编码都算畸形；只在本进程内存比对，不把密钥交回 shell
    if isinstance(obj, str):
        return (key in obj) or (b64 in obj)
    if isinstance(obj, dict):
        return any(echoes_secret(v, key, b64) for v in obj.values())
    if isinstance(obj, list):
        return any(echoes_secret(v, key, b64) for v in obj)
    return False


def send():
    validate_api()
    key = read_key(True)
    b64 = base64.b64encode((key + ":").encode()).decode("ascii")
    with open(os.path.join(tmp, "body.json"), "rb") as f:
        raw = f.read()
    if key.encode() in raw:
        fail(65, "请求体含本机密钥，已拒绝")

    ERR_CODE_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,64}\Z", re.ASCII)
    AGENT_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9])bc-")
    BRACKET_CODE_RE = re.compile(r"\A\[([^\[\]]+)\](?:\s+.*|\Z)", re.DOTALL)

    def reject_const(_):
        raise ValueError("non_json")

    def has_agent_id(obj):
        pending = [obj]
        while pending:
            cur = pending.pop()
            if isinstance(cur, dict):
                for k, v in cur.items():
                    if k in ("id", "agentId") and v is not None and v != "":
                        return True
                    if isinstance(k, str) and AGENT_PREFIX_RE.search(k):
                        return True
                    pending.append(v)
            elif isinstance(cur, list):
                pending.extend(cur)
            elif isinstance(cur, str):
                if AGENT_PREFIX_RE.search(cur):
                    return True
        return False

    def extract_code(eb):
        def text(v):
            if v is None or isinstance(v, bool):
                return ""
            return str(v).strip() if isinstance(v, (str, int, float)) else ""

        is_json, raw_code = False, ""
        try:
            j = json.loads(eb)
            is_json = True
            if isinstance(j, dict):
                ev = j.get("error")
                err = ev if isinstance(ev, dict) else {}
                raw_code = text(err.get("code")) or text(j.get("code"))
                if not raw_code and isinstance(ev, str) and ev.strip().lower() != "error":
                    raw_code = ev.strip()
        except (ValueError, RecursionError):
            pass
        bm = BRACKET_CODE_RE.match(raw_code)
        if bm is not None:
            raw_code = bm.group(1)
        out_code = raw_code if (ERR_CODE_RE.fullmatch(raw_code) and not echoes_secret(raw_code, key, b64)) else "unknown"
        return is_json, raw_code, out_code

    req = urllib.request.Request(E["_CD_API"].rstrip("/") + "/v0/agents", data=raw, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Basic " + b64)
    handlers = [NoRedirect]
    if E["_CD_HOST"] == "127.0.0.1":
        # 回环基址（只会出现在测试副本里）显式不走环境代理；HTTPS 生产基址保持系统默认
        # （代理只能看到 CONNECT 的主机名，看不到认证头）
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=120) as resp:
            data = resp.read(1 << 20)
    except urllib.error.HTTPError as e:
        raw_eb = b""
        body_complete = False
        try:
            cl_vals = e.headers.get_all("Content-Length") if e.headers else None
            expected_len = None
            cl_ok = True
            if cl_vals:
                if len(cl_vals) == 1 and re.fullmatch(r"[0-9]+", cl_vals[0].strip()):
                    expected_len = int(cl_vals[0].strip())
                else:
                    cl_ok = False
            if cl_ok and (expected_len is None or expected_len <= 65536):
                raw_eb = e.read(65537)
                if len(raw_eb) <= 65536 and (expected_len is None or len(raw_eb) == expected_len):
                    body_complete = True
            else:
                raw_eb = e.read(65536)
        except Exception:
            raw_eb = b""
            body_complete = False
        eb = raw_eb.decode("utf-8", "replace")
        is_json, raw_code, err_code = extract_code(eb)
        code_low = raw_code.lower()
        clear_refusal = False
        if body_complete and 400 <= e.code <= 499 and e.code not in (408, 409, 425, 429):
            try:
                parsed = json.loads(raw_eb.decode("utf-8"), parse_constant=reject_const)
            except (UnicodeDecodeError, ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, dict) and not has_agent_id(parsed):
                clear_refusal = True
        # 先按状态：401/403 认证、429 限流；额度关键字只看 HTTP 状态与去首尾空白后的错误码，不输出任何服务端消息正文（402 本身即计费）
        if e.code in (401, 403):
            rc_err, msg_err = 4, "认证失败（HTTP %d %s）" % (e.code, err_code)
        elif e.code == 429:
            rc_err, msg_err = 8, "被限流（HTTP 429 %s），稍后重试" % err_code
        elif e.code == 402 or (is_json and 400 <= e.code < 500 and any(w in code_low for w in QUOTA_WORDS)):
            rc_err, msg_err = 3, "额度或计费类拒绝（HTTP %d %s）：不要去开按量计费，换模型或改用 Claude 云端" % (e.code, err_code)
        else:
            rc_err, msg_err = 5, "接口返回 HTTP %d %s" % (e.code, err_code)
        fail(10 if clear_refusal else rc_err, msg_err)
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError):
        fail(9, "网络错误")
    try:
        j = json.loads(data.decode("utf-8"))
    except ValueError:
        fail(6, "接口返回不是 JSON")
    if echoes_secret(j, key, b64):
        fail(7, "接口返回缺代理 id（或字符集不合格）")
    aid = j.get("id") if isinstance(j, dict) else None
    if not isinstance(aid, str) or not AID_RE.match(aid):
        fail(7, "接口返回缺代理 id（或字符集不合格）")
    tgt = j.get("target") if isinstance(j.get("target"), dict) else {}
    url = tgt.get("url")
    if not (isinstance(url, str) and url.startswith("https://") and not re.search(r"\s", url)
            and not BAD_CHARS_ANY.search(url) and len(url) <= 300):
        url = "https://cursor.com/agents?id=" + aid
    with open(os.path.join(tmp, "result"), "w", encoding="utf-8") as f:
        f.write(aid + "\n" + url + "\n")


try:
    {"check": check, "build": build, "send": send}[E["_CD_MODE"]]()
except SystemExit:
    raise
except Exception:
    sys.stderr.write("内部错误（已隐藏细节）\n")
    sys.exit(2)
EOT

# 前言：作为常量，内容对应「只推 workro/<任务 id>、不开 PR、平台约束、完成与提问标记」的约定
read -r -d '' PREAMBLE <<'EOT'
【云端执行者固定约束（脚本自动加入，优先于下文）】
- 只推 workro/@TASK@ 这一个分支；不开 PR；不推默认分支；不 force-push（包括改写已推送的 ask / done 提交）；不打 tag、不删分支、不改仓库设置。
- 不新增依赖；不改下文任务书「允许写入的文件」清单外的文件（CLOUD_ASK.md 除外，仅用于提问）。
- 交付在 macOS（自带 bash 3.2、BSD 工具）上运行，你的环境是 Linux，Linux 上通过不算合格：不得只写 GNU 单平台写法（stat -c、readlink -f、date -d、sed -i 不带后缀、grep -P、find -printf），也不用 macOS 不自带的命令（flock、timeout）；确需双平台时先试 stat -c 再退 stat -f（顺序不可颠倒）；路径比较两侧都取物理路径（cd "$p" && pwd -P）；不用 shell 的 base64 命令，用 python。
- 先跑验收命令记下基线；改完再跑，必须全绿才算完成。
- 完成：最后一个提交的提交信息末行写 Cursor-Task: @TASK@ done，推送后结束。
- 提问：把问题写进仓库根目录 CLOUD_ASK.md 并单独提交，提交信息末行写 Cursor-Task: @TASK@ ask，推送后停下等回答，不要自行猜测继续。
- 推送后用 git ls-remote origin refs/heads/workro/@TASK@ 核对，并在最终回复里贴出该行。
EOT
# --no-tail（审查）用的短前言：只含 PREAMBLE 的标题行、首条与末条，改动时两处同步
read -r -d '' PREAMBLE_NO_TAIL <<'EOT'
【云端执行者固定约束（脚本自动加入，优先于下文）】
- 只推 workro/@TASK@ 这一个分支；不开 PR；不推默认分支；不 force-push（包括改写已推送的 ask / done 提交）；不打 tag、不删分支、不改仓库设置。
- 推送后用 git ls-remote origin refs/heads/workro/@TASK@ 核对，并在最终回复里贴出该行。
EOT
[ "${NO_TAIL}" = 1 ] && PREAMBLE="${PREAMBLE_NO_TAIL}"
PREAMBLE="${PREAMBLE//@TASK@/${TASK}}"

pyrun() {  # $1=模式；本脚本显式设置 python 读取的全部变量，不依赖外部环境里的同名变量
  _CD_MODE="$1" _CD_TMP="${TMP}" _CD_REPO="${REPO}" _CD_TASK="${TASK}" _CD_BASE="${BASE}" _CD_MODEL="${MODEL}" \
    _CD_ENVIRONMENT="${ENVIRONMENT}" \
    _CD_KEY_FILE="${C_KEY_FILE}" _CD_API="${C_API_BASE}" _CD_SCHEME="${C_API_SCHEME}" _CD_HOST="${C_API_HOST}" \
    _CD_PROMPT_FILE="${PROMPT_FILE}" _CD_PURPOSE="${PURPOSE}" _CD_MAXBYTES="${MAX_PROMPT_BYTES}" \
    _CD_STRICT="$((1 - DRY))" _CD_DRY="${DRY}" _CD_PREAMBLE="${PREAMBLE}" \
    _CD_TAIL_FILE="${TAIL_FILE}" _CD_NO_TAIL="${NO_TAIL}" _CD_NO_TAIL_REASON="${NO_TAIL_REASON}" \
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

# ---- 3 任务书入口校验（只读一次；正式派发在此严格读密钥）----
pyrun check
rc=$?
[ "${rc}" = 0 ] || exit "${rc}"

# 密钥形态扫描（内置正则；取值前清掉同名环境变量，须非空且命中已知样例，否则失败关闭）
unset SECRET_RE _LB
_LB="${_C_SECRET_LB}"
SECRET_RE="${_C_SECRET_RE}"
[ -n "${SECRET_RE:-}" ] || die 2 "无法读取密钥形态正则"
SAMPLE="sk-"; SAMPLE=" ${SAMPLE}aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
[[ "${SAMPLE}" =~ ${SECRET_RE} ]] || die 2 "密钥形态正则不命中已知样例，疑似被篡改，失败关闭"
for f in prompt purpose reason environment; do
  if { [ "${f}" = "reason" ] || [ "${f}" = "environment" ]; } && [ ! -f "${TMP}/${f}.txt" ]; then
    continue
  fi
  LC_ALL=C "${C_GREP}" -a -E -q -e "${SECRET_RE}" < "${TMP}/${f}.txt" 2>/dev/null
  rc=$?
  case "${rc}" in
    0)
      if [ "${f}" = "reason" ]; then
        die 65 "--no-tail-reason 命中密钥形态扫描，已拒绝（请移除凭据后重试）"
      fi
      if [ "${f}" = "environment" ]; then
        die 65 "--environment 命中密钥形态扫描，已拒绝（请移除凭据后重试）"
      fi
      die 65 "任务书或 purpose 命中密钥形态扫描，已拒绝（请移除凭据后重试）"
      ;;
    1) ;;
    *) die 2 "密钥形态扫描命令出错（rc=${rc}），失败关闭" ;;
  esac
done
read -r PURPOSE < "${TMP}/purpose.txt" || true

# @TEST_HOOK_AFTER_CHECK@

# ---- 4 拼装请求体 ----
pyrun build || exit $?
if [ "${DRY}" = 1 ]; then
  emit_record
  exit 0
fi

# ---- 4.5 余量预检（ADR-037）：按本次实际模型看 Cursor 窗口，低于阈值或暂停即拒绝（rc 3，不发请求）；
#      余量未知（capacity rc 4）告警预检是盲的后照常派发；脚本缺失或其它错误只告警照常派发 ----
if [ -f "${C_CAPACITY}" ]; then
  /bin/bash "${C_CAPACITY}" select block --require cursor --model "${MODEL}" > "${TMP}/capacity.txt" 2> "${TMP}/capacity.err"
  rc=$?
  case "${rc}" in
    0) ;;
    3) cat "${TMP}/capacity.err" >&2; die 3 "Cursor 余量不足，未派发（换上面建议的通道，或等恢复后重试）" ;;
    4) printf 'WARN: 读不到 Cursor 余量，预检是盲的，照常派发\n' >&2 ;;
    *) printf 'WARN: 余量预检失败（rc=%s），照常派发\n' "${rc}" >&2 ;;
  esac
else
  printf 'WARN: 缺余量预检脚本 %s，照常派发\n' "${C_CAPACITY##*/}" >&2
fi

# ---- 5 引用快照（失败关闭；文件名带时间与进程号，同一任务再次派发不覆盖旧快照）----
REMOTE="${C_REMOTE_PREFIX}${REPO}.git"
case "${REMOTE}" in -*) die 2 "远端地址不得以连字符开头" ;; esac
mkdir -p "${REFS_DIR}" 2>/dev/null || die 2 "无法创建引用快照目录"
read -r SNAPNAME < "${TMP}/snapname"
_REFS_TRY=0
_REFS_OK=0
while [ "${_REFS_TRY}" -lt 3 ]; do
  _REFS_TRY=$((_REFS_TRY + 1))
  if "${C_GIT}" ls-remote --symref -- "${REMOTE}" > "${TMP}/refs.txt" 2>/dev/null; then
    _REFS_OK=1
    break
  fi
  if [ "${_REFS_TRY}" -ge 3 ]; then
    break
  fi
  case "${_REFS_TRY}" in
    1) sleep 2 || exit $? ;;
    2) sleep 5 || exit $? ;;
  esac
done
if [ "${_REFS_OK}" != 1 ]; then
  die 10 "无法读取远端引用，未发送请求，未启动代理"
fi
cp "${TMP}/refs.txt" "${REFS_DIR}/${SNAPNAME}" || die 2 "无法写引用快照"

# ---- 6 发请求（后台运行再 wait，使信号能立即触发清理）----
pyrun send &
CHILD=$!
wait "${CHILD}"
rc=$?
CHILD=""
[ "${rc}" = 0 ] || { case "${rc}" in 2|3|4|5|6|7|8|9|10|65) exit "${rc}" ;; *) exit 2 ;; esac; }
{ read -r AID; read -r AURL; } < "${TMP}/result"

# ---- 7 经现有登记器登记（带锁、整文件重写；登记簿位置由本脚本常量指定；失败只告警）----
cloud_task_register_launch

emit_record
printf 'agent=%s branch=%s url=%s\n' "${AID}" "${BRANCH}" "${AURL}"
exit 0
