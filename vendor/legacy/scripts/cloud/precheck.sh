#!/bin/bash
# cloud/precheck.sh — 云端交付本机预检：在临时克隆里合 main、查 macOS/bash3.2 陷阱、跑受影响冒烟（不碰调用者主仓）
#
# 用法：
#   bash scripts/cloud/precheck.sh <远端分支> [--agent <Cursor agent id>] [--followup]
#
# 退出码：0 通过 / 1 失败 / 3 与 origin/main 合并冲突 / 2 环境错误 / 64 用法错
# 汇总行：PASS 或 FAIL；FAIL 时附带各项首行 FAIL 文本（截断）
#
# 环境（测试覆盖用，勿在生产依赖）：
#   CLOUD_PRECHECK_GIT CLOUD_PRECHECK_CURL CLOUD_PRECHECK_ORIGIN
#   CLOUD_PRECHECK_CLONE_ROOT — 已准备好的检出根（跳过 clone，仍在本目录合 main）
#   CLOUD_PRECHECK_CURSOR_API — API 基址（缺省 https://api.cursor.com）
#   CLOUD_PRECHECK_KEY_FILE — API key 文件（缺省 ~/.config/cursor/api-key）
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT_LIB="$(cd "${HERE}/../lib" && pwd)"
if [ -f "${ROOT_LIB}/wf-layout.sh" ]; then
  # shellcheck source=../lib/wf-layout.sh
  . "${ROOT_LIB}/wf-layout.sh"
fi
GIT="${CLOUD_PRECHECK_GIT:-git}"
CURL="${CLOUD_PRECHECK_CURL:-curl}"
WT_SH="${ROOT_LIB}/with-timeout.sh"
SMOKE_TO=900
CURSOR_API="${CLOUD_PRECHECK_CURSOR_API:-https://api.cursor.com}"
KEY_FILE="${CLOUD_PRECHECK_KEY_FILE:-${HOME}/.config/cursor/api-key}"

usage() {
  sed -n '2,/^set -u$/p' "$0" | sed '$d' >&2
  exit 64
}

# ---- 冒烟关联表（路径前缀 / 精确名 → 冒烟名前缀或列表）----
# 改动的 tests/smoke-*.sh 自身必跑；下列为目录关联（合并去重，不跑含 browser / site-audit / headless 的项）
# scripts/legion/*     → tests/smoke-legion-*
# scripts/vm/*         → tests/smoke-vm-*
# scripts/console/merge-branch.sh → tests/smoke-merge-branch*
# scripts/console/*.py → smoke-console-ui smoke-console-ro
smoke_is_browser() {
  case "$1" in
    *browser*|*site-audit*|*headless*) return 0 ;;
  esac
  return 1
}

add_smoke_name() {
  local n="$1" cur="${2:-}"
  [ -n "${n}" ] || { printf '%s' "${cur}"; return 0; }
  smoke_is_browser "${n}" && { printf '%s' "${cur}"; return 0; }
  case "
${cur}
" in
    *"
${n}
"*) ;;
    *) cur="${cur}${cur:+
}${n}" ;;
  esac
  printf '%s' "${cur}"
}

is_pure_doc() {
  case "$1" in
    docs/*|*.md) return 0 ;;
  esac
  return 1
}

collect_smokes_from_files() {
  local files="$1" prefix="${2:-}" smokes="" f base s
  while IFS= read -r f; do
    [ -n "${f}" ] || continue
    case "${f}" in
      \"*|*\\*) continue ;;
    esac
    if [ -n "${prefix}" ]; then
      case "${f}" in
        "${prefix}"*) f="${f#"${prefix}"}" ;;
        *) continue ;;
      esac
    fi
    case "${f}" in
      tests/smoke-*.sh)
        base="${f#tests/}"; base="${base%.sh}"
        smokes="$(add_smoke_name "${base}" "${smokes}")"
        ;;
      scripts/legion/*)
        for s in tests/smoke-legion-*.sh; do
          [ -f "${s}" ] || continue
          base="${s#tests/}"; base="${base%.sh}"
          smokes="$(add_smoke_name "${base}" "${smokes}")"
        done
        ;;
      scripts/vm/*)
        for s in tests/smoke-vm-*.sh; do
          [ -f "${s}" ] || continue
          base="${s#tests/}"; base="${base%.sh}"
          smokes="$(add_smoke_name "${base}" "${smokes}")"
        done
        ;;
      scripts/console/merge-branch.sh)
        for s in tests/smoke-merge-branch*.sh; do
          [ -f "${s}" ] || continue
          base="${s#tests/}"; base="${base%.sh}"
          smokes="$(add_smoke_name "${base}" "${smokes}")"
        done
        ;;
      scripts/console/*.py)
        smokes="$(add_smoke_name "smoke-console-ui" "${smokes}")"
        smokes="$(add_smoke_name "smoke-console-ro" "${smokes}")"
        ;;
    esac
  done <<EOF_FILES
${files}
EOF_FILES
  printf '%s' "${smokes}"
}

# ---- GNU / bash3.2 陷阱（与 merge-branch / guard-patterns 口径对齐；双栈 stat 行除外）----
check_gnu_and_bash32() {
  local f="$1" ln line hit="" rc=0
  [ -f "${f}" ] || return 0
  ln=0
  while IFS= read -r line || [ -n "${line}" ]; do
    ln=$(( ln + 1 ))
  case "${line}" in
    \#*) continue ;;
  esac
    case "${line}" in
      *guard-patterns:allow=* ) continue ;;
    esac
    hit=""
    case "${line}" in
      *readlink\ -f*) hit="readlink -f" ;;
      *date\ -d*) hit="date -d" ;;
      *grep\ -P*) hit="grep -P" ;;
      *find\ *-printf*) hit="find -printf" ;;
      *\ timeout\ *|timeout\ *) hit="timeout" ;;
      *flock\ *) hit="flock" ;;
      *mapfile\ *) hit="mapfile" ;;
      *declare\ -A*) hit="关联数组 declare -A" ;;
      *\$\{*\,,*}*) hit='${var,,} 小写展开' ;;
      *\&\>\>*) hit="&>>" ;;
      *stat\ -c*)
        case "${line}" in
          *stat\ -f*) ;;
          *) hit="stat -c（无同行情退 stat -f）" ;;
        esac
        ;;
    esac
    if [ -z "${hit}" ] && printf '%s' "${line}" | grep -qE 'sed[[:space:]]+-i([^[:alnum:]._]|$)'; then
      case "${line}" in
        *sed\ -i\ *\'\'*|*sed\ -i\ *\"\"*|*sed\ -i.backup*|*sed\ -i.bak*|*sed\ -i.tmp*) ;;
        *sed\ -i.[[:alnum:]]*) ;;
        *) hit="sed -i 无备份后缀" ;;
      esac
    fi
    if [ -z "${hit}" ]; then
      case "${line}" in
        *set\ -u*|*set\ -o\ nounset*)
          : ;;
      esac
      case "${line}" in
        *'${'*'[@]}"'*|*'"${'*'[@]}"'*)
          case "${line}" in
            *'${'*'[@]+'* ) ;;
            *) hit='未保护的 "${arr[@]}"（bash 3.2 + set -u）' ;;
          esac
          ;;
      esac
    fi
    if [ -n "${hit}" ]; then
      printf 'FAIL: GNU/bash32 %s:%s: %s\n' "${f}" "${ln}" "${hit}"
      rc=1
    fi
  done < "${f}"
  return "${rc}"
}

check_shell_syntax() {
  local f="$1"
  [ -f "${f}" ] || return 0
  /bin/bash -n "${f}" 2>/dev/null
}

check_py_compile() {
  local f="$1"
  [ -f "${f}" ] || return 0
  python3 -I -B -m py_compile "${f}" 2>/dev/null
}

redact_secrets() {
  sed -e 's/\(ibk_\)[A-Za-z0-9_-]\{8,\}/\1…/g' \
      -e 's/\(sk-\)[A-Za-z0-9_-]\{8,\}/\1…/g' \
      -e 's/\(ghp_\)[A-Za-z0-9_-]\{8,\}/\1…/g' \
      -e 's#://[^/@]*@#://***@#g'
}

resolve_origin_url() {
  if [ -n "${CLOUD_PRECHECK_ORIGIN:-}" ]; then
    printf '%s' "${CLOUD_PRECHECK_ORIGIN}"
    return 0
  fi
  local top url
  top=$("${GIT}" rev-parse --show-toplevel 2>/dev/null) || top=""
  [ -n "${top}" ] || return 1
  url=$("${GIT}" -C "${top}" config --get remote.origin.url 2>/dev/null) || url=""
  [ -n "${url}" ] || return 1
  case "${url}" in
    *://*@*) printf 'ERROR: origin 含嵌入凭据，请改用 SSH 或净 URL\n' >&2; return 1 ;;
  esac
  printf '%s' "${url}"
}

BRANCH=""
AGENT_ID=""
DO_FOLLOWUP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --agent) [ $# -ge 2 ] || usage; AGENT_ID="$2"; shift 2 ;;
    --followup) DO_FOLLOWUP=1; shift ;;
    -h|--help) usage ;;
    --) shift; break ;;
    -* ) usage ;;
    *)
      [ -z "${BRANCH}" ] && BRANCH="$1" || usage
      shift
      ;;
  esac
done
[ -n "${BRANCH}" ] || usage
case "${BRANCH}" in
  origin/*) BRANCH="${BRANCH#origin/}" ;;
esac

FAIL_LINES=""
note_fail() {
  local line="$1"
  FAIL_LINES="${FAIL_LINES}${FAIL_LINES:+
}${line}"
}

CLEANUP=""
WORK=""
if [ -n "${CLOUD_PRECHECK_CLONE_ROOT:-}" ]; then
  WORK=$(cd "${CLOUD_PRECHECK_CLONE_ROOT}" && pwd -P) || {
    printf 'FAIL: 无法进入 CLOUD_PRECHECK_CLONE_ROOT\n'
    exit 2
  }
else
  ORIGIN=$(resolve_origin_url) || {
    printf 'FAIL: 无法解析 origin（不在 git 仓且未设 CLOUD_PRECHECK_ORIGIN）\n'
    exit 2
  }
  WORK=$(mktemp -d) || exit 2
  CLEANUP="${WORK}"
  trap 'rm -rf "${CLEANUP:-}"' EXIT
  if ! "${GIT}" clone --depth 50 -b "${BRANCH}" "${ORIGIN}" "${WORK}/wt" >/dev/null 2>&1; then
    if ! "${GIT}" clone --depth 50 "${ORIGIN}" "${WORK}/wt" >/dev/null 2>&1; then
      printf 'FAIL: git clone 失败\n'
      exit 2
    fi
    if ! "${GIT}" -C "${WORK}/wt" checkout "${BRANCH}" >/dev/null 2>&1; then
      printf 'FAIL: 无法检出分支 %s\n' "${BRANCH}"
      exit 2
    fi
  fi
  WORK=$(cd "${WORK}/wt" && pwd -P)
fi

# 取相对 origin/main 的改动文件（合入前先算，避免 merge 后三点 diff 被清空）
if ! "${GIT}" -C "${WORK}" fetch origin main:refs/remotes/origin/main --depth 50 >/dev/null 2>&1; then
  "${GIT}" -C "${WORK}" fetch origin main >/dev/null 2>&1 \
    || { printf 'FAIL: fetch origin/main 失败\n'; exit 2; }
  if ! "${GIT}" -C "${WORK}" show-ref --verify --quiet refs/remotes/origin/main 2>/dev/null; then
    mf=$("${GIT}" -C "${WORK}" rev-parse FETCH_HEAD 2>/dev/null) || mf=""
    [ -n "${mf}" ] && "${GIT}" -C "${WORK}" update-ref refs/remotes/origin/main "${mf}" \
      || { printf 'FAIL: 无法建立 origin/main\n'; exit 2; }
  fi
fi
CHANGED=$("${GIT}" -C "${WORK}" -c core.quotepath=off diff --name-only origin/main...HEAD 2>/dev/null) || CHANGED=""
[ -n "${CHANGED}" ] || CHANGED=$("${GIT}" -C "${WORK}" -c core.quotepath=off diff --name-only origin/main HEAD 2>/dev/null) || CHANGED=""

# 合 origin/main（浅克隆重 fetch 时须显式写入 origin/main，否则 merge 报 not something we can merge）
if ! "${GIT}" -C "${WORK}" merge --no-edit origin/main >/dev/null 2>&1; then
  conf=$("${GIT}" -C "${WORK}" -c core.quotepath=off diff --name-only --diff-filter=U 2>/dev/null) || conf=""
  [ -n "${conf}" ] || conf=$("${GIT}" -C "${WORK}" status --porcelain | awk '/^UU /{print $2}')
  printf 'FAIL: 合并 origin/main 冲突\n'
  while IFS= read -r c; do
    [ -n "${c}" ] && printf '  conflict: %s\n' "${c}"
  done <<EOF_CONF
${conf}
EOF_CONF
  exit 3
fi

# 静态检查（按行读取，支持含空格/中文路径；仍以引号开头或含反斜杠则判失败不静默丢弃）
BAD_PATH_FAIL=0
while IFS= read -r f; do
  [ -n "${f}" ] || continue
  case "${f}" in
    \"*|*\\*)
      note_fail "FAIL: 变更路径含引号或反斜杠，无法安全匹配: ${f}"
      BAD_PATH_FAIL=1
      continue
      ;;
  esac
  case "${f}" in
    *.sh)
      if ! check_shell_syntax "${WORK}/${f}"; then
        msg=$(/bin/bash -n "${WORK}/${f}" 2>&1 | head -n 1)
        note_fail "FAIL: bash -n ${f}: ${msg}"
      else
        gtmp=$(mktemp) || exit 2
        if ! check_gnu_and_bash32 "${WORK}/${f}" >"${gtmp}" 2>&1; then
          while IFS= read -r line; do
            [ -n "${line}" ] && note_fail "${line}"
          done < "${gtmp}"
        fi
        rm -f "${gtmp}"
      fi
      ;;
    *.py)
      if ! check_py_compile "${WORK}/${f}"; then
        msg=$(python3 -I -B -m py_compile "${WORK}/${f}" 2>&1 | head -n 1)
        note_fail "FAIL: py_compile ${f}: ${msg}"
      fi
      ;;
  esac
done <<EOF_STATIC
${CHANGED}
EOF_STATIC

# 冒烟（单仓布局下去前缀选冒烟、在子项目根里运行；判定失败告警，空前缀遇 workflow/ 路径判失败）
SUB_WORK="${WORK}"
SUB_PREFIX=""
LAYOUT_RC=0
if type wf_layout >/dev/null 2>&1; then
  if wf_layout "${WORK}"; then
    SUB_WORK="${WF_SUB_ROOT}"
    SUB_PREFIX="${WF_PREFIX}"
  else
    LAYOUT_RC=$?
    printf 'WARN: wf_layout 判定失败 (rc=%s)，按空前缀继续\n' "${LAYOUT_RC}" >&2
  fi
fi

IN_SCOPE_COUNT=0
NON_DOC_COUNT=0
OUT_OF_SCOPE_COUNT=0
WF_EMPTY_FAIL=0
if [ -n "${CHANGED}" ]; then
  while IFS= read -r f; do
    [ -n "${f}" ] || continue
    case "${f}" in
      \"*|*\\*) continue ;;
    esac
    if [ -z "${SUB_PREFIX}" ]; then
      case "${f}" in
        workflow/*)
          if [ "${WF_EMPTY_FAIL}" -eq 0 ]; then
            note_fail "FAIL: 布局前缀为空但变更含 workflow/ 路径（${f}），疑似布局标志缺失或识别失败（wf_layout rc=${LAYOUT_RC}）"
            WF_EMPTY_FAIL=1
          fi
          ;;
      esac
      IN_SCOPE_COUNT=$(( IN_SCOPE_COUNT + 1 ))
      is_pure_doc "${f}" || NON_DOC_COUNT=$(( NON_DOC_COUNT + 1 ))
    else
      case "${f}" in
        "${SUB_PREFIX}"*)
          IN_SCOPE_COUNT=$(( IN_SCOPE_COUNT + 1 ))
          rel="${f#"${SUB_PREFIX}"}"
          is_pure_doc "${rel}" || NON_DOC_COUNT=$(( NON_DOC_COUNT + 1 ))
          ;;
        *)
          OUT_OF_SCOPE_COUNT=$(( OUT_OF_SCOPE_COUNT + 1 ))
          ;;
      esac
    fi
  done <<EOF_SCOPE
${CHANGED}
EOF_SCOPE
fi

SMOKES=""
if [ -n "${CHANGED}" ]; then
  SMOKES=$(cd "${SUB_WORK}" && collect_smokes_from_files "${CHANGED}" "${SUB_PREFIX}")
fi
if [ "${IN_SCOPE_COUNT}" -gt 0 ] && [ "${NON_DOC_COUNT}" -gt 0 ] && [ -z "${SMOKES}" ] && [ "${WF_EMPTY_FAIL}" -eq 0 ] && [ "${BAD_PATH_FAIL}" -eq 0 ]; then
  note_fail "FAIL: 改动 ${IN_SCOPE_COUNT} 个文件但未选中任何冒烟"
fi
if [ -n "${SMOKES}" ]; then
  while IFS= read -r t; do
    [ -n "${t}" ] || continue
    sf="tests/${t}.sh"
    [ -f "${SUB_WORK}/${sf}" ] || { note_fail "FAIL: 缺冒烟 ${SUB_PREFIX}${sf}"; continue; }
    logf=$(mktemp) || exit 2
    rc=0
    ( cd "${SUB_WORK}" && bash "${WT_SH}" --label "precheck:${t}" "${SMOKE_TO}" -- /bin/bash "tests/${t}.sh" ) >"${logf}" 2>&1 || rc=$?
    if [ "${rc}" != 0 ]; then
      fl=$(grep -m1 '^FAIL' "${logf}" 2>/dev/null || true)
      [ -n "${fl}" ] || fl=$(grep -m1 'FAIL:' "${logf}" 2>/dev/null || true)
      [ -n "${fl}" ] || fl="FAIL: ${t} rc=${rc}"
      note_fail "${fl}"
    fi
    rm -f "${logf}"
  done <<EOF_SMOKES
${SMOKES}
EOF_SMOKES
fi

# 汇总
if [ -n "${SUB_PREFIX}" ] && [ "${OUT_OF_SCOPE_COUNT}" -gt 0 ] && [ "${IN_SCOPE_COUNT}" -eq 0 ]; then
  printf 'OUT-OF-SCOPE\n'
  note_fail "有 ${OUT_OF_SCOPE_COUNT} 个文件在 ${SUB_PREFIX} 之外，本预检未覆盖，请改用对应项目的预检"
fi

if [ -z "${FAIL_LINES}" ]; then
  if [ "${OUT_OF_SCOPE_COUNT}" -gt 0 ]; then
    printf 'PASS (branch=%s; 有 %s 个文件在 %s 之外，本预检未覆盖)\n' "${BRANCH}" "${OUT_OF_SCOPE_COUNT}" "${SUB_PREFIX}"
  else
    printf 'PASS (branch=%s)\n' "${BRANCH}"
  fi
  exit 0
fi

if [ "${OUT_OF_SCOPE_COUNT}" -gt 0 ] && [ "${IN_SCOPE_COUNT}" -gt 0 ]; then
  note_fail "有 ${OUT_OF_SCOPE_COUNT} 个文件在 ${SUB_PREFIX} 之外，本预检未覆盖"
fi

SUMMARY="${FAIL_LINES}"
SUMMARY=$(printf '%s' "${SUMMARY}" | redact_secrets | head -c 4000)
firsts=""
while IFS= read -r line; do
  [ -z "${line}" ] && continue
  firsts="${firsts}${firsts:+ | }${line}"
done <<EOF_FAILS
${FAIL_LINES}
EOF_FAILS
printf 'FAIL %s\n' "$(printf '%s' "${firsts}" | head -c 1200)"

if [ "${DO_FOLLOWUP}" = 1 ] && [ -n "${AGENT_ID}" ]; then
  if [ ! -f "${KEY_FILE}" ]; then
    printf 'WARN: followup 跳过（缺 API key 文件）\n' >&2
  else
    msg="云端交付本机预检未通过，请按 macOS / bash 3.2 约束修复并推送到同一分支 ${BRANCH}。

${SUMMARY}

约束：双栈 stat 先试 stat -c 再 stat -f；禁用 readlink -f、date -d、grep -P、find -printf、timeout、flock、mapfile、declare -A、\${var,,}、无后缀 sed -i；set -u 时空数组用 \${a[@]+\"\${a[@]}\"}；测试隔离且 python3 -I -B。"
    msg=$(printf '%s' "${msg}" | redact_secrets | head -c 4000)
    export _CP_AGENT="${AGENT_ID}" _CP_MSG="${msg}" _CP_API="${CURSOR_API}" _CP_KEY_FILE="${KEY_FILE}"
    if ! python3 -I -B -c '
import base64, json, os, sys, urllib.error, urllib.request
aid = os.environ["_CP_AGENT"]
text = os.environ["_CP_MSG"]
api = os.environ["_CP_API"].rstrip("/")
path = os.environ["_CP_KEY_FILE"]
try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as f:
        key = f.read().strip()
except OSError:
    sys.exit(2)
if len(key) < 8:
    sys.exit(2)
url = "%s/v0/agents/%s/followup" % (api, aid)
body = json.dumps({"prompt": {"text": text}}, ensure_ascii=False).encode("utf-8")
req = urllib.request.Request(url, data=body, method="POST")
req.add_header("Content-Type", "application/json")
req.add_header("Authorization", "Basic " + base64.b64encode((key + ":").encode()).decode("ascii"))
try:
    with urllib.request.urlopen(req, timeout=120) as resp:
        resp.read()
except urllib.error.HTTPError as e:
    sys.stderr.write("followup HTTP %s\n" % e.code)
    sys.exit(1)
' 2>/dev/null; then
      printf 'WARN: followup 发送失败\n' >&2
    fi
    unset _CP_AGENT _CP_MSG _CP_API _CP_KEY_FILE
  fi
fi

exit 1