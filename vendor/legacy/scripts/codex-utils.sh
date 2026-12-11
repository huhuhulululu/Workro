#!/usr/bin/env bash
# codex-utils.sh — 共享工具函数，供 codex-cli / grok-cli runner 引用
#
# ⚠️ 两 runner 共享层：本文件同时被 codex-cli/runner.sh 与 grok-cli/runner.sh source
#    （grok runner 走 "$SCRIPT_DIR/../codex-utils.sh" 相对路径，是刻意不变量）。
#    改动本文件后必须 `scripts/codex-cli/test-all.sh` + `tests/smoke-grok-cli.sh` 齐绿。

SECRETS_TO_STRIP=(
  ANTHROPIC_API_KEY OPENAI_API_KEY
  DATABASE_URL DATABASE_PASSWORD
  AWS_SECRET_ACCESS_KEY AWS_ACCESS_KEY_ID
  GITHUB_TOKEN STRIPE_SECRET_KEY
)

strip_secrets() {
  local unset_args=()
  for var in "${SECRETS_TO_STRIP[@]}"; do
    unset_args+=("-u" "$var")
  done
  env "${unset_args[@]}" "$@"
}

# glob_to_regex — allowed/forbidden_writes 的统一 glob→regex 转换(单一真相源)
# 语义: ** 跨目录(.*), * 不跨 /([^/]*), ? 单字符(.), 其余字面量
# 供 codex-cli/runner.sh / grok-cli/runner.sh / contract-interpreter.sh 共用,保证各 lane 判定一致
# (递归意图必须显式用 **,如 src/db/**;src/* 不匹配 src/deep/n.txt)
#
# 转义口径: 除 * ? 外的全部 ERE 元字符 . + | ( ) [ ] { } ^ $ 与 \ 一律按字面量转义。
# 少转一个就会把 allowed_writes 变成"更宽的正则"——例如 `a+b.txt` 未转义时 `+` 是量词,
# 会让 `aab.txt` 意外通过 policy 门(H7)。逐字符扫描而非串式 ${//},因为 `}` 的
# ${g//\}/\\}} 在 bash 3.2 下会被解析错(实测产出 `^…}$` 尾巴,静默放行全部匹配)。
glob_to_regex() {
  local g="$1" out="" c i n
  g="${g//\\/\\\\}"
  n=${#g}; i=0
  while [ "$i" -lt "$n" ]; do
    c="${g:$i:1}"
    case "$c" in
      '.'|'+'|'|'|'('|')'|'['|']'|'{'|'}'|'^'|'$') out="$out\\$c" ;;
      *) out="$out$c" ;;
    esac
    i=$((i+1))
  done
  g="$out"
  g="${g//\*\*/__GS__}"; g="${g//\*/[^/]*}"
  g="${g//__GS__/.*}"; g="${g//\?/.}"
  printf '^%s$' "$g"
}

check_companion() {
  local companion="$1"
  [[ -f "$companion" ]] || { echo "ERROR: companion not found: $companion" >&2; return 1; }
}

check_empty_output() {
  local outfile="$1"
  [[ -s "$outfile" ]] || { echo "ERROR: empty output from Codex" >&2; return 1; }
}

preflight_check() {
  local companion="$1"
  check_companion "$companion" || return 1
  command -v node >/dev/null 2>&1 || { echo "ERROR: node not found in PATH" >&2; return 1; }
  command -v jq >/dev/null 2>&1 || { echo "ERROR: jq not found in PATH" >&2; return 1; }
  # 轻量可用性检查（失败不硬阻止，只 WARN）— status payload 无 auth 字段，
  # 以 status 命令 exit 0 且输出为可解析 JSON 判定 companion 可用
  local status_json
  if status_json=$(node "$companion" status --json 2>/dev/null) \
    && jq -e . >/dev/null 2>&1 <<<"$status_json"; then
    echo "Codex companion status: OK" >&2
  else
    echo "WARN: Codex companion status check failed — run: codex login if execution fails" >&2
  fi
}

validate_resume() {
  local state_file=".claude-state/pipeline-state.json"
  [[ -f "$state_file" ]] || return 1
  local phase
  phase=$(jq -r '.current_phase' "$state_file")
  if [[ $phase -ge 1 ]] && [[ ! -f ".claude-state/plan.md" ]]; then
    echo "WARN: plan.md missing, cannot safely resume from phase $phase" >&2
    return 1
  fi
  if [[ $phase -ge 4 ]] && [[ ! -f ".claude-state/pre-phase4-ref" ]]; then
    echo "WARN: pre-phase4-ref missing, Phase 5 diff range will be incorrect" >&2
    return 1
  fi
  return 0
}
