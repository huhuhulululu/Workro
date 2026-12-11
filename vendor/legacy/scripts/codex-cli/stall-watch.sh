#!/usr/bin/env bash
# stall-watch.sh — CLI runner 的 stall 检测守护
#
# ⚠️ 两 runner 共享层：codex-cli/runner.sh 与 grok-cli/runner.sh 都调它
#    （grok runner 走 "$SCRIPT_DIR/../codex-cli/stall-watch.sh" 相对路径，是刻意不变量）。
#    改动本文件后必须 `scripts/codex-cli/test-all.sh` + `tests/smoke-grok-cli.sh` 齐绿。
#
# 用法:
#   stall-watch.sh <events.jsonl> <pid> [stall_seconds] [terminal_regex]
#
# 行为:
#   - 监控 events.jsonl 的 mtime
#   - 超过 stall_seconds 无新事件 → SIGTERM pid (5s 宽限) → SIGKILL
#   - 检测到 terminal_regex 命中 → 退出 0 (正常)
#   - 被监控进程自然消失 → 退出 0 (正常)
#   - 触发 stall kill → 退出 124 (与 timeout 命令同语义)
#
# 设计:
#   - 仅靠文件 mtime,不读文件内容,避免与 runner 抢资源
#   - 默认 stall_seconds=90 (codex 偶发 Reconnecting... 通常 30-60s 内回来)
#   - poll 间隔 5s,足够灵敏
#   - 第 4 参 terminal_regex 默认 = codex 的 turn.(completed|failed),不传即零回归;
#     grok lane 传 '"type":"(end|error)"'。调用方务必用单引号(内含双引号)

set -u

EVENTS_FILE="${1:?Usage: stall-watch.sh <events.jsonl> <pid> [stall_seconds] [terminal_regex]}"
CODEX_PID="${2:?Missing pid}"
STALL_SECONDS="${3:-90}"
DEFAULT_TERMINAL_REGEX='"type":"turn\.(completed|failed)"'
TERMINAL_REGEX="${4:-$DEFAULT_TERMINAL_REGEX}"
# poll 间隔可由 STALL_POLL_INTERVAL 覆盖(默认 5,与原实现一致 — 零行为变更)。
# 存在的理由: 调用方 `wait` 本 watcher 收 rc 时,正常路径也要付一个 poll 周期的等待;
# 回归测试跑几十个秒级场景时 5s×N 会把套件拖垮。生产不设该变量即维持 5s。
POLL_INTERVAL="${STALL_POLL_INTERVAL:-5}"
if ! [[ "$POLL_INTERVAL" =~ ^[0-9]+$ ]] || [[ "$POLL_INTERVAL" -lt 1 ]]; then
  POLL_INTERVAL=5
fi

# 校验 pid 是数字
if ! [[ "$CODEX_PID" =~ ^[0-9]+$ ]]; then
  echo "ERROR: codex_pid must be numeric, got: $CODEX_PID" >&2
  exit 2
fi

# mtime 双格式探测: BSD (stat -f %m) 优先,GNU (stat -c %Y) 兜底。
# 不能写成 `stat -f %m f || stat -c %Y f`: GNU stat 把 -f 解释成 filesystem 模式,
# 会输出无关信息污染捕获。每个候选都用纯数字校验把关。
get_mtime() {
  local f="$1" m
  if m=$(stat -f %m "$f" 2>/dev/null) && [[ "$m" =~ ^[0-9]+$ ]]; then
    printf '%s' "$m"; return 0
  fi
  if m=$(stat -c %Y "$f" 2>/dev/null) && [[ "$m" =~ ^[0-9]+$ ]]; then
    printf '%s' "$m"; return 0
  fi
  return 1
}

# 等 events 文件出现 (codex 启动有延迟)
deadline=$(($(date +%s) + 30))
while [[ ! -f "$EVENTS_FILE" ]]; do
  if (( $(date +%s) > deadline )); then
    echo "ERROR: events file never appeared: $EVENTS_FILE" >&2
    exit 2
  fi
  sleep 1
done

echo "[stall-watch] watching pid=$CODEX_PID events=$EVENTS_FILE stall=${STALL_SECONDS}s terminal=$TERMINAL_REGEX" >&2

while true; do
  # codex 进程没了就退出
  if ! kill -0 "$CODEX_PID" 2>/dev/null; then
    echo "[stall-watch] codex pid $CODEX_PID exited" >&2
    exit 0
  fi

  # 检查是否已到达终态事件 (默认 turn.completed / turn.failed)
  # 注意: codex lane 里 error 事件是 transient (Reconnecting...),不是终态,不能匹配;
  #       grok lane 的 error 是失败终态,由调用方用第 4 参把它纳入正则
  if grep -qE "$TERMINAL_REGEX" "$EVENTS_FILE" 2>/dev/null; then
    echo "[stall-watch] terminal event detected, exiting" >&2
    exit 0
  fi

  # mtime 检测 — 探测失败必须显式报错退出,绝不静默兜底成"刚活动"(那会让 stall 保护永不触发)
  now=$(date +%s)
  if ! mtime=$(get_mtime "$EVENTS_FILE"); then
    echo "ERROR: [stall-watch] 无法读取 $EVENTS_FILE 的 mtime (BSD 'stat -f %m' 与 GNU 'stat -c %Y' 均失败) — stall 保护不可用,退出" >&2
    exit 2
  fi
  idle=$((now - mtime))

  if (( idle > STALL_SECONDS )); then
    echo "[stall-watch] STALL detected (${idle}s no new events) — killing pid $CODEX_PID" >&2
    kill -TERM "$CODEX_PID" 2>/dev/null || true
    sleep 5
    if kill -0 "$CODEX_PID" 2>/dev/null; then
      echo "[stall-watch] SIGTERM ignored, escalating to SIGKILL" >&2
      kill -KILL "$CODEX_PID" 2>/dev/null || true
    fi
    exit 124
  fi

  sleep "$POLL_INTERVAL"
done
