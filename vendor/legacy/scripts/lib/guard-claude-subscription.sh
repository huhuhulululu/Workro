#!/usr/bin/env bash
# guard-claude-subscription.sh — 本机订阅路径启动 claude 前，拒绝会压过订阅登录的按量密钥（被 source，不直接执行）
#
#   guard_claude_subscription
#       环境变量 ANTHROPIC_API_KEY、ANTHROPIC_AUTH_TOKEN 任一非空则拒绝（stderr 一句说明，只写变量名不写值）。
#       显式放行：LEGION_ALLOW_ANTHROPIC_METERED=1（按量密钥场景）。
#       成功返回 0；拒绝返回 1。
#       拒绝时 stderr 第一行是固定机器可读标记 GUARD_CLAUDE_SUB_MARKER（调用方认标记，不认后面的中文说明）。

GUARD_CLAUDE_SUB_MARKER="LEGION-GUARD-REJECT:claude-subscription"

guard_claude_subscription() {
  [ "${LEGION_ALLOW_ANTHROPIC_METERED:-}" = "1" ] && return 0
  local miss=""
  # ${var:+x} 只判断非空；set -x 的跟踪里是 x，不是变量值。
  if [ -n "${ANTHROPIC_API_KEY:+x}" ]; then
    miss="ANTHROPIC_API_KEY"
  fi
  if [ -n "${ANTHROPIC_AUTH_TOKEN:+x}" ]; then
    if [ -n "$miss" ]; then miss="${miss}、"; fi
    miss="${miss}ANTHROPIC_AUTH_TOKEN"
  fi
  if [ -n "$miss" ]; then
    printf '%s\n' "${GUARD_CLAUDE_SUB_MARKER}" >&2
    printf '%s\n' "拒绝启动本机 claude：环境已设置 ${miss}，会覆盖订阅登录；请 unset 或设 LEGION_ALLOW_ANTHROPIC_METERED=1 显式走按量密钥。" >&2
    return 1
  fi
  return 0
}