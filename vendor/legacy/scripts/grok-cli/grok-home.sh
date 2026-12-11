#!/usr/bin/env bash
# grok-home.sh — 审计门（audit.sh）、runner.sh、certify.sh 共用：每次运行一个私有 grok 家目录（ADR-051）
#
# 为什么：grok 读 $GROK_HOME 下的 config / sandbox / hooks / skills / 记忆 / 会话，沙箱 minimal 基底也放行整个
# $GROK_HOME。用真实 ~/.grok 时，被审内容诱导模型读到的是带刷新令牌的凭据、其他项目的会话记录与记忆。
# 私有家目录里只有本次运行生成的配置、渲染出的 sandbox.toml 和去掉刷新令牌的凭据副本：
#   - 凭据副本只有访问令牌（约 6 小时有效），审计进程不能续期，也就不会轮换掉真凭据的刷新令牌
#   - 访问令牌余量不足时，先在沙箱外用 `grok models` 加提前量零额度续期（gh_ensure_token）
# 只 source，不直接执行。所有函数失败返回非 0，不 exit。bash 3.2 兼容。

gh_src_auth() {
  local s="${GROK_AUTH_SOURCE:-}"
  case "$s" in
    /*) ;;
    *) return 1 ;;
  esac
  case "$s" in
    *..*) return 1 ;;
  esac
  printf '%s\n' "$s"
}

# 路径只许绝对路径与安全字符：渲染进 TOML 双引号字符串，引号、反斜杠、换行都会改写配置
gh_safe_path() {
  case "$1" in
    /*) ;;
    *) return 1 ;;
  esac
  case "$1" in
    *[!A-Za-z0-9._/@+\ -]*) return 1 ;;
  esac
  return 0
}

# ISO 8601（UTC，可带小数秒）→ 纪元秒；BSD date 与 GNU date 都支持
gh_epoch() {
  local ts="${1%%.*}"
  ts="${ts%Z}"
  date -j -u -f '%Y-%m-%dT%H:%M:%S' "$ts" +%s 2>/dev/null || date -u -d "${ts}Z" +%s 2>/dev/null
}

# 源凭据里访问令牌的剩余秒数（多条登录取最小值）；读不到返回 1
gh_auth_ttl() {
  local f exp e now
  f=$(gh_src_auth) || return 1
  exp=$(jq -r '[.[]? | .expires_at? // empty] | min // empty' "$f" 2>/dev/null) || return 1
  [ -n "$exp" ] || return 1
  e=$(gh_epoch "$exp") || return 1
  [ -n "$e" ] || return 1
  now=$(date -u +%s)
  printf '%s\n' "$((e - now))"
}

# 剩余不足 $1 秒就在沙箱外续期一次（grok models 不调用模型）；续期后仍不足返回 1
gh_ensure_token() {
  local need="$1" ttl
  ttl=$(gh_auth_ttl) || return 1
  [ "$ttl" -ge "$need" ] && return 0
  GROK_AUTH_EARLY_INVALIDATION_SECS=$((need + 600)) grok models < /dev/null > /dev/null 2>&1
  ttl=$(gh_auth_ttl) || return 1
  [ "$ttl" -ge "$need" ]
}

# gh_render_profiles <模板> <专属临时目录> [额外只读目录...] → stdout
gh_render_profiles() {
  local tpl="$1" rt="$2" extra="" d
  shift 2
  [ -f "$tpl" ] || return 1
  gh_safe_path "$rt" || return 1
  gh_safe_path "$HOME" || return 1
  for d in "$@"; do
    gh_safe_path "$d" || return 1
    extra="${extra}, \"${d}\""
  done
  # 替换值已过 gh_safe_path，不含 sed 的分隔符 | 与替换元字符 \ &
  case "$rt$HOME$extra" in *'|'*|*'&'*) return 1 ;; esac
  sed -e "s|__EXTRA_RO__|${extra}|g" -e "s|__RUN_TMP__|${rt}|g" -e "s|__HOME__|${HOME}|g" "$tpl"
}

# gh_make_home <家目录> <专属临时目录> <模板> <令牌比对文件> [额外只读目录...]
# 建 0700 家目录：config.toml、sandbox.toml、去刷新令牌的 auth.json（0600）；令牌比对文件供 gh_token_in 用
gh_make_home() {
  local home="$1" rt="$2" tpl="$3" tok="$4" src
  shift 4
  src=$(gh_src_auth) || return 1
  [ -s "$src" ] || return 1
  jq -e 'type == "object" and ([.[]? | .key? // empty] | length) > 0' "$src" > /dev/null 2>&1 || return 1
  gh_safe_path "$home" && gh_safe_path "$rt" || return 1
  ( umask 077 && mkdir -p "$home" "$rt" ) || return 1
  chmod 700 "$home" "$rt" || return 1
  gh_render_profiles "$tpl" "$rt" "$@" > "$home/sandbox.toml" || return 1
  cat > "$home/config.toml" <<EOF || return 1
[cli]
auto_update = false

[memory]
enabled = false

[compat.claude]
skills = false
rules = false
agents = false
mcps = false
hooks = false
sessions = false

[compat.cursor]
skills = false
rules = false
agents = false
mcps = false
hooks = false
sessions = false

[compat.codex]
sessions = false

[shell_environment_policy]
inherit = "core"
set = { TMPDIR = "${rt}/", GIT_CONFIG_GLOBAL = "/dev/null", GIT_CONFIG_NOSYSTEM = "1", GIT_PAGER = "cat", PAGER = "cat" }
EOF
  ( umask 077 && jq 'map_values(del(.refresh_token))' "$src" > "$home/auth.json" ) || { rm -f "$home/auth.json"; return 1; }
  ( umask 077 && jq -r '.[]? | .key? // empty' "$home/auth.json" > "$tok" ) || { rm -f "$home/auth.json" "$tok"; return 1; }
  chmod 600 "$home/auth.json" "$tok" || return 1
  [ -s "$tok" ] || { rm -f "$home/auth.json" "$tok"; return 1; }
  # grep 工具用 $GROK_HOME/vendor 下的 rg（1.0.92 实测：缺它 grep 报 No such file）；复制实体，链接指回 ~/.grok 沙箱读不到
  local vendor
  vendor="$(dirname "$src")/vendor"
  if [ -d "$vendor" ]; then
    cp -RL "$vendor" "$home/vendor" || return 1
  fi
  return 0
}

# 删凭据副本与令牌比对文件（任何退出路径都要调）
gh_scrub() {
  [ -n "${1:-}" ] && rm -f "$1/auth.json"
  [ -n "${2:-}" ] && rm -f "$2"
  return 0
}

# gh_token_in <令牌比对文件> <文件或目录...>：任一处含访问令牌返回 0；比对文件缺失也返回 0（失败必响）
# 目录递归扫（会话记录里存着工具结果：模型读过凭据副本，这里就会命中，1.0.92 实测）
# 令牌只经 -f 文件传给 grep，不进命令行参数
gh_token_in() {
  local tok="$1"
  shift
  [ -s "$tok" ] || return 0
  grep -rqF -f "$tok" -- "$@" 2>/dev/null
}

# gh_session_dir <家目录> <会话 id>
gh_session_dir() {
  [ -n "${2:-}" ] || return 1
  find "$1/sessions" -maxdepth 2 -type d -name "$2" 2>/dev/null | head -1
}

# gh_sandbox_enforced <家目录> <会话 id> <profile>：会话摘要记录的 profile 一致且 enforced 为布尔 true
gh_sandbox_enforced() {
  local d
  d=$(gh_session_dir "$1" "$2") || return 1
  [ -n "$d" ] && [ -f "$d/summary.json" ] || return 1
  jq -e --arg p "$3" '.sandbox_profile == $p and .sandbox_outcome.enforced == true' "$d/summary.json" > /dev/null 2>&1
}

# gh_env <家目录> <专属临时目录>：填 GH_ENV 数组，给 `env -i "${GH_ENV[@]}" grok …` 用
# 调用方环境一律不继承（XAI_API_KEY 会把计费切到按量，GROK_* 会改行为）
# GROK_FAKE_MODEL_URL（只认 http://127.0.0.1:<端口>）：把模型请求指向本机假模型，供 certify P0 与测试零额度验证沙箱
gh_env() {
  local fake="${GROK_FAKE_MODEL_URL:-}" port
  if [ -n "$fake" ]; then
    port="${fake#http://127.0.0.1:}"
    case "$port" in ''|*[!0-9]*) return 1 ;; esac
  fi
  GH_ENV=(
    "PATH=${GH_PATH:-$PATH}"
    "HOME=$HOME"
    "LANG=${LANG:-C}"
    "TERM=${TERM:-dumb}"
    "TMPDIR=$2/"
    "GROK_HOME=$1"
    "GROK_DISABLE_API_KEY_AUTH=1"
    "GROK_DISABLE_AUTOUPDATER=1"
    "GROK_CLAUDE_RULES_ENABLED=false"
    "GROK_CLAUDE_SKILLS_ENABLED=false"
    "GROK_CLAUDE_AGENTS_ENABLED=false"
    "GROK_CLAUDE_MCPS_ENABLED=false"
    "GROK_CLAUDE_HOOKS_ENABLED=false"
    "GROK_CURSOR_RULES_ENABLED=false"
    "GROK_CURSOR_SKILLS_ENABLED=false"
    "GROK_CURSOR_AGENTS_ENABLED=false"
    "GROK_CURSOR_MCPS_ENABLED=false"
    "GROK_CURSOR_HOOKS_ENABLED=false"
    "GROK_MEMORY=0"
    "GROK_SUBAGENTS=0"
    "GROK_WORKFLOWS=0"
    "GROK_WEB_FETCH=0"
    "GROK_TELEMETRY_ENABLED=0"
    "GROK_TELEMETRY_TRACE_UPLOAD=0"
    "DISABLE_TELEMETRY=1"
    "DISABLE_ERROR_REPORTING=1"
    "GIT_STATE_STOP_GATE=off"
  )
  if [ -n "$fake" ]; then
    # 只改对话地址；模型清单仍取真实服务（拿清单不调用模型；改了它 --model 会报 unknown model id，1.0.92 实测）
    GH_ENV+=("GROK_CLI_CHAT_PROXY_BASE_URL=$fake" "GROK_XAI_API_BASE_URL=$fake" "GROK_HEADLESS_RETRY_DEADLINE_SECS=5")
  fi
  return 0
}
