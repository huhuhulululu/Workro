#!/usr/bin/env bash
# providers/instabox.sh : Instabox 服务商实现（脱敏收录，供同目录上层 provider.sh 分发；bash 3.2 / BSD 工具兼容）。
# 建机 / 删机 / 租约走同仓 vendor/legacy/scripts/vm/lease.sh 与 instabox-api.sh；
# exec / push / pull 走 WORKRO_INSTABOX_BIN（缺省 instabox），INSTABOX_API_KEY 只在子 shell 环境里，不进 argv。
# 不用服务商 Secrets / Vault（建机后强制核对选择为空，否则删机拒绝）。
set -u
IB_HERE="$(cd "$(dirname "$0")" && pwd -P)"
VM_DIR="${IB_HERE}/.."
# shellcheck disable=SC1091
. "${VM_DIR}/lease.sh"
IB_BIN="${WORKRO_INSTABOX_BIN:-instabox}"

ib_acct_ok() { vm_acct_ok "${1:-}"; }
ib_mid_ok() { case "${1:-}" in m_?*) ;; *) return 1 ;; esac; case "$1" in *[!A-Za-z0-9_-]*) return 1 ;; esac; }
ib_wl_dir() {
  local st
  st=$(vm_state_dir) && [ -n "$st" ] || return 2
  printf '%s/machines' "$st"
}
ib_account_of() {
  local wd
  wd=$(ib_wl_dir) && [ -n "$wd" ] || return 2
  [ -f "${wd}/$1" ] && sed -n '1p' "${wd}/$1"
}
# 服务商 stderr 脱敏：key、令牌、Bearer、长随机串一律打码
ib_scrub() {
  sed -E -e 's/ibk_[A-Za-z0-9_.-]+/ibk_***/g' -e 's/(sk|ghp|gho|ghu|ghs|ghr)[-_][A-Za-z0-9_-]{16,}/***/g' \
    -e 's/[Bb]earer +[A-Za-z0-9._~+\/=-]+/Bearer ***/g' -e 's/[A-Za-z0-9_-]{40,}/***/g'
}
# 以账户 key 运行 instabox CLI：key 经 vm_key_read 取，只放子 shell 环境；stderr 脱敏后再输出。
ib_cli() {
  local acct="$1" ed rc own=1 inner; shift
  if [ -n "${IB_ERR_DIR:-}" ]; then
    ed="${IB_ERR_DIR}"
    own=0
  else
    ed=$(mktemp -d "${TMPDIR:-/tmp}/ib-err.XXXXXX") || return 2
    chmod 700 "$ed" || { rm -rf "$ed"; return 2; }
  fi
  if [ "${IB_STDIN:-0}" = 1 ]; then exec 3<&0 || { [ "$own" = 1 ] && rm -rf "$ed"; return 2; }; fi
  (
    INSTABOX_API_KEY=$(vm_key_read "$acct") || exit 2
    export INSTABOX_API_KEY
    if [ "${IB_STDIN:-0}" = 1 ]; then exec "${IB_BIN}" "$@" <&3 2>"$ed/raw"; fi
    exec "${IB_BIN}" "$@" </dev/null 2>"$ed/raw"
  ) &
  inner=$!
  if [ "${IB_STDIN:-0}" = 1 ]; then exec 3<&- || true; fi
  if [ "$own" = 1 ]; then
    trap 'kill -TERM "$inner" 2>/dev/null; wait "$inner" 2>/dev/null; rm -rf "$ed"; exit 143' TERM HUP INT PIPE QUIT
  fi
  wait "$inner"
  rc=$?
  if [ -f "$ed/raw" ]; then ib_scrub < "$ed/raw" >&2; fi
  if [ "$own" = 1 ]; then
    rm -rf "$ed"
    trap - TERM HUP INT PIPE QUIT
  else
    rm -f "$ed/raw"
  fi
  return "$rc"
}
ib_spec_dims() {
  case "$1" in -|"") printf '' ;; 2x4) printf '2 4096' ;; 4x8) printf '4 8192' ;; *) return 1 ;; esac
}
ib_op_deadline() {
  case "${VM_OP_DEADLINE:-}" in
    ""|*[!0-9]*) VM_OP_DEADLINE=600 ;;
    *) VM_OP_DEADLINE=$((10#$VM_OP_DEADLINE)) ;;
  esac
  _vm_deadline_arm
}

IB_EJ_JQ='
def err($m): {v:1,status:"error",exit_code:null,signal:null,timed_out:false,oom_killed:null,truncated:false,invalid_utf8:false,stdout:"",stderr:"",error:$m,duration_ms:null,raw_rc:$r};
def isint: type=="number" and . == floor;
def base($o; $st; $ec): {v:1,status:$st,exit_code:$ec,signal:null,timed_out:false,oom_killed:(if $o.oomKilled == null then null else $o.oomKilled end),truncated:$o.truncated,invalid_utf8:($o.invalidUtf8 // false),stdout:$o.stdout,stderr:$o.stderr,error:null,duration_ms:($o.durationMs // null),raw_rc:$r};
if $pre != "" then err($pre)
elif (length != 1) or (.[0]|type) != "object" then err("不可解析：输出不是恰好一个 JSON 对象")
else .[0] as $o
  | if ($o|has("error")) and $o.error != null then
      err(if ($o.error|type)=="object" then "\($o.error.code // "error"): \($o.error.message // "")"
          elif ($o.error|type)=="string" then "error: \($o.error)" else "error: (无法解读的 error 字段)" end)
    elif (($o.stdout|type)!="string") or (($o.stderr|type)!="string") or (($o.timedOut|type)!="boolean") or (($o.truncated|type)!="boolean") then err("缺字段：stdout / stderr / timedOut / truncated 缺失或类型不符")
    elif (($o|has("exitCode")) and $o.exitCode != null and ((($o.exitCode|isint)|not) or $o.exitCode < 0 or $o.exitCode > 255)) then err("缺字段：exitCode 类型不符或超出 0 到 255")
    elif (($o.oomKilled != null) and (($o.oomKilled|type)!="boolean")) or (($o.invalidUtf8 != null) and (($o.invalidUtf8|type)!="boolean")) or (($o.durationMs != null) and (($o.durationMs|isint|not) or $o.durationMs < 0)) or (($o.signal != null) and ((($o.signal|type)!="string") or ($o.signal==""))) then err("缺字段：oomKilled / invalidUtf8 / durationMs / signal 类型不符")
    else ($o.exitCode // null) as $ec
      | if $o.timedOut then
          (if $r == 124 then base($o; "timeout"; $ec) + {timed_out:true} else err("超时标记与 CLI 返回码不符（timedOut 为真但返回码是 \($r)，应为 124）") end)
        elif ($o.signal != null) then
          (if ($ec != null and $r == $ec) or ($ec == null and $r != 0) then base($o; "killed"; $ec) + {signal:$o.signal} else err("信号结果与返回码不符（返回码 \($r)，exitCode \($ec)）") end)
        elif $ec == null then err("缺 exitCode（无信号、未超时却没有退出码）")
        elif $r == $ec then base($o; "exited"; $ec)
        elif $r == 65 and $ec == 0 and $o.invalidUtf8 == true then base($o; "exited"; $ec)
        else err("CLI 返回码 \($r) 与 exitCode \($ec) 不一致") end
    end
end'
ib_ej_emit() {
  local f="$1" r="$2" pre="${3:-}" obj e
  if [ -z "$pre" ]; then
    if [ "$f" = - ] || [ ! -f "$f" ]; then pre="不可解析：没有输出"
    elif [ "$(wc -c < "$f" | tr -d ' ')" -gt 16777216 ]; then pre="不可解析：输出超过 16 MiB"
    elif ! jq -e -s 'length == 1 and (.[0]|type) == "object"' < "$f" >/dev/null 2>&1; then pre="不可解析：输出不是恰好一个 JSON 对象"
    fi
  fi
  if [ -n "$pre" ]; then obj=$(jq -cn --argjson r "$r" --arg pre "$pre" "[] | ${IB_EJ_JQ}")
  else obj=$(jq -c -s --argjson r "$r" --arg pre "" "${IB_EJ_JQ}" < "$f") || obj=$(jq -cn --argjson r "$r" --arg pre "不可解析：翻译失败" "[] | ${IB_EJ_JQ}"); fi
  if [ "$(printf '%s' "$obj" | jq -r .status)" = error ]; then
    e=$(printf '%s' "$obj" | jq -r '.error | gsub("[\r\n]+"; " ")' | ib_scrub)
    printf '%s' "$obj" | jq -c --arg e "$e" '.error = ($e | .[0:500])'
    return 4
  fi
  printf '%s\n' "$obj"
}

act="${1:-}"; shift || true
case "$act" in
  accounts) lease_accounts ;;
  caps)
    acct="${1:-}"; ib_acct_ok "$acct" || exit 2
    cap=$(lease_effective_cap "$acct") || exit 2
    mcap=$(vm_account_field "$acct" monthly_minutes_cap 2>/dev/null); case "$mcap" in ""|*[!0-9]*) mcap=600 ;; esac
    rank="null"; okj="true"; sp=$(vm_shared_path) || sp=""
    if [ -z "$sp" ] || [ ! -f "$sp" ]; then
      okj="false"
    else
      parsed=$(jq -r 'if (.instabox|type)!="object" then "bad" elif (.instabox|has("quota_route")|not) or .instabox.quota_route == null then "none" elif (.instabox.quota_route|type)!="array" then "bad" elif ([.instabox.quota_route[]|type=="string" and test("^[A-Za-z0-9_-]{1,32}$")]|all)|not then "bad" else "ok" end' "$sp" 2>/dev/null) || parsed="bad"
      case "$parsed" in
        ok)
          rank=$(jq -r --arg id "$acct" '[.instabox.quota_route|to_entries[]|select(.value==$id)|.key]|.[0]//empty' "$sp" 2>/dev/null)
          case "$rank" in ""|*[!0-9]*) rank="null" ;; esac ;;
        none) rank="null"; okj="true" ;;
        *) rank="null"; okj="false" ;;
      esac
    fi
    jq -nc --argjson c "$cap" --argjson m "$mcap" --argjson r "$rank" --argjson ok "$okj" '{tier:"instabox",max_concurrent:$c,specs:["2x4","4x8"],max_runtime:false,labels:true,root:true,cost_visible:true,accept:true,cap_machine_minutes_month:$m,route_rank:(if ($r|type)=="number" then $r else null end),route_order_ok:$ok}' ;;
  create)
    acct="${1:-}"; spec="${2:--}"; image="${3:-}"; tlabel="${4:-}"; elabel="${5:-}"; mins="${6:-60}"; pin="${7:-}"
    [ "$pin" != "-" ] || pin=""
    ib_acct_ok "$acct" || exit 2
    case "$pin" in *[!A-Za-z0-9_-]*) echo "instabox: 钉住的镜像 ID 非法" >&2; exit 2 ;; esac
    case "$tlabel$elabel" in *[!A-Za-z0-9._:-]*) echo "instabox: 标签含非法字符" >&2; exit 2 ;; esac
    case "$mins" in ""|*[!0-9]*) exit 2 ;; esac
    [ "$mins" -ge 1 ] && [ "$mins" -le 1440 ] || { echo "instabox: 最长运行分钟须在 1..1440" >&2; exit 2; }
    case "$image" in ""|*[!A-Za-z0-9._@:-]*) echo "instabox: 镜像标识非法" >&2; exit 2 ;; esac
    dims=$(ib_spec_dims "$spec") || { echo "instabox: 不支持的规格 ${spec}" >&2; exit 2; }
    lease_cooling "$acct" && { echo "instabox: 账户 ${acct} 在 429 冷却中" >&2; exit 3; }
    VM_TEMPLATE=""; VM_SNAPSHOT=""; IMAGE_ID=""
    case "$image" in
      template:*) VM_TEMPLATE="${image#template:}" ;;
      *)
        VM_SNAPSHOT="$image"
        vm_repo_guard "${PROVIDER_REPO:-}" || exit 2
        if vm_call "$acct" GET /snapshots && [ "$VM_CODE" = 200 ]; then
          IMAGE_ID=$(printf '%s' "$VM_BODY" | jq -r --arg i "$image" '((.snapshots // .items // .) | if type=="array" then . else [] end) | map(select(.id==$i or .name==$i)) | .[0].id // empty' 2>/dev/null)
          case "$IMAGE_ID" in ""|*[!A-Za-z0-9_-]*) IMAGE_ID="" ;; esac
        fi
        if [ -n "$pin" ]; then
          if [ -n "$IMAGE_ID" ] && [ "$IMAGE_ID" != "$pin" ]; then
            echo "instabox: 快照名 ${image} 与钉住的 ${pin} 不一致，拒绝建机" >&2
            exit 4
          fi
          IMAGE_ID="$pin"; VM_SNAPSHOT="$pin"
        elif [ -n "$IMAGE_ID" ]; then VM_SNAPSHOT="$IMAGE_ID"; fi ;;
    esac
    export VM_TEMPLATE VM_SNAPSHOT
    VM_VCPUS="${dims%% *}"; VM_MEMMIB="${dims##* }"; [ -n "$dims" ] || { VM_VCPUS=""; VM_MEMMIB=""; }
    VM_MAXRUN="$mins"; [ "$(vm_account_field "$acct" tier 2>/dev/null)" != free ] || VM_MAXRUN=""
    VM_DELETE_AFTER=$(( (mins + 15) * 60 )); [ "$VM_DELETE_AFTER" -le 7200 ] || VM_DELETE_AFTER=7200
    case "${PROVIDER_CALL:-}" in *[!A-Za-z0-9._:-]*) echo "instabox: 调用标签含非法字符" >&2; exit 2 ;; esac
    VM_META_TASK="$tlabel"; VM_META_EXEC="$elabel"; VM_META_CALL="${PROVIDER_CALL:-}"
    export VM_VCPUS VM_MEMMIB VM_MAXRUN VM_DELETE_AFTER VM_META_TASK VM_META_EXEC VM_META_CALL
    ib_op_deadline
    lease_open_adhoc "$acct" "writer-${tlabel}" || { _vm_deadline_disarm; echo "instabox: 临时创建记录建不出来" >&2; exit 2; }
    lease_vm_create "${PROVIDER_REPO:-}"; rc=$?
    _vm_deadline_disarm
    if [ "$rc" != 0 ]; then
      if [ "$rc" = 5 ]; then
        mid=$(lease_get vm_id)
        if ib_mid_ok "$mid"; then
          _lease_machine_write "$mid" "$acct" "${VM_DELETE_AFTER:-5400}" || true
        fi
      fi
      lease_release
      exit "$rc"
    fi
    mid=$(lease_get vm_id)
    ib_mid_ok "$mid" || { lease_release; exit 5; }
    _lease_machine_write "$mid" "$acct" "${VM_DELETE_AFTER:-5400}" || { lease_release; exit 5; }
    bad=""
    if vm_call "$acct" GET "/machines/${mid}" && [ "$VM_CODE" = 200 ]; then
      printf '%s' "$VM_BODY" | jq -e --arg t "$tlabel" '(.metadata.legion_task // "") == $t' >/dev/null 2>&1 || bad="标签核对不符"
    else bad="查不到机器（HTTP ${VM_CODE:-?}）"; fi
    if [ -z "$bad" ]; then
      if vm_call "$acct" GET "/machines/${mid}/secrets" && [ "$VM_CODE" = 200 ]; then
        printf '%s' "$VM_BODY" | jq -e '(.secrets // []) as $s | (.envSecrets // []) as $e | (.directSecrets // []) as $d
          | (($s|type)=="array" and ($s|length)==0 and ($e|length)==0 and ($d|length)==0)' >/dev/null 2>&1 || bad="带有 Org Secrets 或 Vault 选择"
      else bad="查不到 Secrets 状态（HTTP ${VM_CODE:-?}）"; fi
    fi
    if [ -n "$bad" ]; then
      echo "instabox: 机器 ${mid} 建后核对失败（${bad}），按失败关闭删机" >&2
      lease_vm_delete; drc=$?
      lease_release
      wd=$(ib_wl_dir) || wd=""
      [ "$drc" = 0 ] && { [ -n "$wd" ] && rm -f "${wd}/${mid}"; exit 4; }
      exit 5
    fi
    lease_release
    printf '%s\n' "$mid"
    [ -z "$IMAGE_ID" ] || printf 'image_id=%s\n' "$IMAGE_ID" ;;
  exec)
    mid="${1:-}"; tmo="${2:-60}"; cmd="${3:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    case "$tmo" in ""|*[!0-9]*) tmo=60 ;; esac
    [ "$tmo" -ge 1 ] || tmo=1; [ "$tmo" -le 600 ] || tmo=600
    ib_cli "$acct" exec "$mid" --timeout "$tmo" -- "$cmd" ;;
  exec-stdin)
    mid="${1:-}"; tmo="${2:-60}"; cmd="${3:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    case "$tmo" in ""|*[!0-9]*) tmo=60 ;; esac
    [ "$tmo" -ge 1 ] || tmo=1; [ "$tmo" -le 600 ] || tmo=600
    IB_STDIN=1 ib_cli "$acct" exec "$mid" --timeout "$tmo" --stdin -- "$cmd" ;;
  exec-json)
    mid="${1:-}"; tmo="${2:-}"; cmd="${3:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    case "$tmo" in ""|*[!0-9]*) exit 2 ;; esac
    [ "$tmo" -ge 1 ] && [ "$tmo" -le 600 ] || exit 2
    [ -n "$cmd" ] || exit 2
    vm_key_read "$acct" >/dev/null 2>&1 || { ib_ej_emit - 0 "适配器故障：账户密钥不可读"; exit 4; }
    ejd=$(mktemp -d "${TMPDIR:-/tmp}/ib-ej.XXXXXX") || { ib_ej_emit - 0 "适配器故障：临时文件建不出来"; exit 4; }
    chmod 700 "$ejd"; ejo="${ejd}/out"
    ib_ej_clean() { [ -z "${ejd:-}" ] || rm -rf "$ejd"; ejd=""; }
    trap 'ib_ej_clean' EXIT
    IB_ERR_DIR="$ejd" ib_cli "$acct" exec "$mid" --json --timeout "$tmo" -- "$cmd" > "$ejo" &
    ejp=$!
    trap 'kill -TERM "$ejp" 2>/dev/null; wait "$ejp" 2>/dev/null; ib_ej_clean; exit 143' TERM HUP INT PIPE QUIT
    wait "$ejp"; ejr=$?
    trap 'ib_ej_clean' EXIT
    ib_ej_emit "$ejo" "$ejr"; ejrc=$?
    ib_ej_clean
    trap - EXIT
    exit "$ejrc" ;;
  job-start)
    mid="${1:-}"; cmd="${2:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    jout=$(ib_cli "$acct" exec --background "$mid" --json -- "$cmd") || exit 5
    jid=$(printf '%s' "$jout" | jq -r '.jobId // empty' 2>/dev/null)
    case "$jid" in ""|*[!A-Za-z0-9_-]*) echo "instabox: exec --background 没有返回合法作业 ID" >&2; exit 5 ;; esac
    printf '%s\n' "$jid" ;;
  job-wait)
    mid="${1:-}"; jid="${2:-}"; wsec="${3:-60}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    case "$jid" in ""|*[!A-Za-z0-9_-]*) exit 2 ;; esac; case "$wsec" in ""|*[!0-9]*) wsec=60 ;; esac
    ib_cli "$acct" jobs wait "$mid" "$jid" --timeout "${wsec}s" --json ;;
  job-kill)
    mid="${1:-}"; jid="${2:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    case "$jid" in ""|*[!A-Za-z0-9_-]*) exit 2 ;; esac
    ib_cli "$acct" jobs kill "$mid" "$jid" ;;
  push)
    mid="${1:-}"; src="${2:-}"; dst="${3:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    [ -f "$src" ] || exit 2
    ib_cli "$acct" push "$mid" "$src" "$dst" -p ;;
  pull)
    mid="${1:-}"; src="${2:-}"; dst="${3:-}"
    ib_mid_ok "$mid" || exit 2; acct=$(ib_account_of "$mid"); ib_acct_ok "$acct" || exit 2
    ib_cli "$acct" pull "$mid" "$src" "$dst" ;;
  delete)
    mid="${1:-}"; dacct="${2:-}"; ib_mid_ok "$mid" || exit 2
    wd=$(ib_wl_dir) && [ -n "$wd" ] || exit 2
    rec="${wd}/${mid}"
    vm_cleanup_guard
    if [ -f "$rec" ]; then
      dacct=$(sed -n '1p' "$rec")
    else
      ib_acct_ok "$dacct" || { echo "instabox: 无机器 ${mid} 的本机记录" >&2; exit 5; }
      iid=$(vm_install_id) && [ -n "$iid" ] || { echo "instabox: install_id 读取失败，拒绝按 id 直删" >&2; exit 5; }
      lbl=$(ib_cli "$dacct" ls --json 2>/dev/null | jq -r --arg m "$mid" --arg iid "$iid" '[.[]? | select(.id==$m)][0] | if (.metadata.wfvt_install // "") == $iid then (.metadata.legion_task // "") else "" end' 2>/dev/null)
      case "$lbl" in ""|*[!A-Za-z0-9._:-]*) echo "instabox: 机器 ${mid} 不属本机安装或无标签，拒绝直删" >&2; exit 5 ;; esac
    fi
    ib_acct_ok "$dacct" || exit 2
    ib_op_deadline
    didem=$(vm_uuid)
    vm_mutate "$dacct" DELETE "/machines/${mid}" "" "$didem" "$mid"; rc=$?
    if [ "$rc" = 2 ]; then _vm_deadline_disarm; exit 2; fi
    vm_apply_delete "$dacct" "$mid" 1; drc=$?
    if [ "$drc" = 9 ]; then
      didem=$(vm_uuid)
      vm_mutate "$dacct" DELETE "/machines/${mid}" "" "$didem" "$mid"; rc=$?
      if [ "$rc" = 2 ]; then _vm_deadline_disarm; exit 2; fi
      vm_apply_delete "$dacct" "$mid" 0; drc=$?
    fi
    _vm_deadline_disarm
    [ "$drc" = 0 ] || exit 5
    rm -f "$rec"
    exit 0 ;;
  list|list-age)
    acct="${1:-}"; ib_acct_ok "$acct" || exit 2
    lsargs=(ls --json)
    if [ -n "${2:-}" ]; then
      case "$2" in *[!A-Za-z0-9._:-]*) echo "instabox: 标签前缀含非法字符" >&2; exit 2 ;; esac
      lsargs+=(--meta "legion_task=$2")
    fi
    iid=$(vm_install_id) && [ -n "$iid" ] || { echo "instabox: install_id 读取失败，list 失败关闭" >&2; exit 2; }
    lsout=$(ib_cli "$acct" "${lsargs[@]}") || { echo "instabox: ls 失败，list 失败关闭" >&2; exit 1; }
    printf '%s' "$lsout" | jq -e 'type=="array"' >/dev/null 2>&1 || { echo "instabox: ls 输出不是 JSON 数组，list 失败关闭" >&2; exit 1; }
    printf '%s' "$lsout" | jq -r --arg p "${2:-}" --arg iid "$iid" --arg age "$([ "$act" = list-age ] && echo 1 || echo 0)" '.[]? | select(((.metadata.legion_task // "") | length) > 0 and ((.metadata.legion_task // "") | startswith($p)) and ((.id // "") | test("^m_[A-Za-z0-9_-]+\\z")))
      | "\(.id)\t\(.metadata.legion_task)\t\(if ((.metadata.wfvt_install // "") == $iid) then "own" else "foreign" end)"
        + (if $age == "1" then "\t" + ((try ((now - ((.createdAt // "") | tostring | sub("\\.[0-9]+"; "") | fromdateiso8601)) | floor | tostring) catch "-")) else "" end)' || exit 1 ;;
  slots)
    acct="${1:-}"; ib_acct_ok "$acct" || exit 2
    tier=$(vm_account_field "$acct" tier 2>/dev/null) || tier=""
    paid=false
    case "$tier" in pro|builder|team) paid=true ;; esac
    lsout=$(IB_ERR_DIR= ib_cli "$acct" ls --json) || { echo "instabox: ls 失败，slots 失败关闭" >&2; exit 1; }
    printf '%s' "$lsout" | jq -ce -s --argjson paid "$paid" '
      if length == 1 and (.[0] | type) == "array" then
        [.[0][] | select(type == "object" and .state != "deleted" and (if $paid then (.state != "suspended" and .state != "stopped") else true end) and (.id | type) == "string" and (.id | test("^m_[A-Za-z0-9_-]+\\z")))]
        | ([.[] | select((.metadata | type) == "object" and (.metadata.legion_task | type) == "string" and ((.metadata.legion_task | length) > 0))] | length) as $l
        | {total: length, labeled: $l, unlabeled: (length - $l)}
      else empty end' 2>/dev/null || { echo "instabox: ls 输出不是单个 JSON 数组，slots 失败关闭" >&2; exit 1; } ;;
  cost)
    acct="${1:-}"; ib_acct_ok "$acct" || exit 2
    sp=$(vm_shared_path) || sp=""
    ccapj=""
    if [ -n "$sp" ] && [ -f "$sp" ]; then
      ccapj=$(jq -c --arg id "$acct" '
        ([.instabox.accounts[]? | select(.id==$id)][0] // {}) | .monthly_usd_cap as $v
        | if $v == null then null
          elif ($v|type) == "string" and ($v|test("^([0-9]+\\.?[0-9]*|\\.[0-9]+)$")) then ($v|tonumber)
          else $v end' "$sp" 2>/dev/null) || ccapj=""
    fi
    [ -n "$ccapj" ] || ccapj='"unreadable"'
    ib_cost_fail() { jq -cn --argjson c "$ccapj" --arg e "$1" '{month_usd:null,remaining_usd:null,cap_usd:$c,rated_until:null,error:$e}'; exit 1; }
    vm_repo_guard "${PROVIDER_REPO:-}" || ib_cost_fail "仓守卫拒绝或未给仓，未发请求"
    vm_call "$acct" GET /usage; crc=$?
    [ "$crc" = 0 ] || ib_cost_fail "usage 请求失败（rc ${crc}）"
    [ "$VM_CODE" = 200 ] || ib_cost_fail "usage 返回 HTTP ${VM_CODE}"
    printf '%s' "$VM_BODY" | jq -ce --argjson c "$ccapj" '
      .cost as $k
      | if ($k|type) == "object" and ($k.costUSD|type) == "number" then
          $k.costUSD as $m
          | (if ($k.creditRemainingUSD|type) == "number" then $k.creditRemainingUSD else null end) as $cred
          | (if ($k.allowanceUSD|type) == "number" then $k.allowanceUSD else null end) as $a
          | (if ($k.overageUSD|type) == "number" then $k.overageUSD else null end) as $o
          | (if ($k.creditsUSD|type) == "number" then $k.creditsUSD else null end) as $credits
          | (if ($k.remainingUSD|type) == "number" then $k.remainingUSD else null end) as $lim
          | (if $c == null then {v:null, bad:false, n:null}
             elif ($c|type) == "number" then
               if $c > 0 then {v:$c, bad:false, n:$c} else {v:$c, bad:true, n:null} end
             else {v:$c, bad:true, n:null} end) as $cap
          | ((($a == null or $a == 0) and $m == 0 and $o == 0 and $cred != null and $cred >= 0 and ($lim == null or $lim >= 0) and ($cap.bad|not) and ($cap.n == null or $m < $cap.n))
             or (($a != null and $a > 0) and $m >= 0 and $m < $a and $o == 0 and $cred != null and $cred >= 0 and ($lim == null or $lim >= 0) and ($cap.bad|not) and ($cap.n == null or $m < $cap.n))) as $ok
          | (if $ok then null elif ($cred != null and $cred < 0) then $cred elif ($lim != null and $lim < 0) then $lim else 0 end) as $rem
          | {month_usd:$m, allowance_usd:$a, overage_usd:$o, credits_usd:$credits,
             credit_remaining_usd:$cred, limit_remaining_usd:$lim,
             remaining_usd:$rem, cap_usd:$cap.v, rated_until:($k.ratedUntil // null)}
        else empty end' 2>/dev/null || ib_cost_fail "usage 响应缺 cost.costUSD 或它不是数字" ;;
  *) echo "instabox: 未知动作 ${act}" >&2; exit 2 ;;
esac
