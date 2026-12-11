#!/usr/bin/env bash
# schema-strict-check.sh — 校验 JSON Schema 是否符合 OpenAI Structured Outputs strict 规则
#
# ⚠️ 两 runner 共享层：codex-cli/runner.sh 与 grok-cli/runner.sh 都调它
#    （grok runner 走 "$SCRIPT_DIR/../codex-cli/schema-strict-check.sh" 相对路径，是刻意不变量）。
#    改动本文件后必须 `scripts/codex-cli/test-all.sh` + `tests/smoke-grok-cli.sh` 齐绿。
#
# OpenAI Strict 规则 (实测 codex CLI 0.129.0 暴露):
#   1. 所有 type:"object" 子模式必须显式声明 additionalProperties: false
#   2. required 数组必须包含 properties 的全部 key (不能漏)
#   3. 顶层 (root) 也适用上述两条
#
# 用法:
#   schema-strict-check.sh <schema.json>
#
# 退出码: 0=合规, 1=有问题
# stdout: 问题列表 (JSON 行)
# stderr: 人读摘要

set -u

SCHEMA="${1:?Usage: schema-strict-check.sh <schema.json>}"
[[ -f "$SCHEMA" ]] || { echo "ERROR: schema not found: $SCHEMA" >&2; exit 2; }
command -v jq >/dev/null || { echo "ERROR: jq not in PATH" >&2; exit 2; }

ISSUES=$(jq '
  def check(p; n):
    if (n | type == "object") and (n.type == "object") and (n.properties | type == "object")
    then
      [
        # 规则 1: additionalProperties 必须显式 false
        (if (n | has("additionalProperties") | not) or n.additionalProperties != false
         then {path: p, rule: "additionalProperties_not_false",
               detail: "object 子模式必须显式声明 additionalProperties: false"}
         else empty end),
        # 规则 2: required 必须包含 properties 全部 key
        ( ((n.properties | keys) - (n.required // [])) as $missing
          | if ($missing | length) > 0
            then {path: p, rule: "required_missing_keys",
                  detail: "required 缺少 properties 中的: \($missing | join(", "))"}
            else empty end)
      ]
    else [] end;
  # root 单独 check (paths(type=="object") 不返回 root 自身)
  check(""; .)
  + [paths(type=="object") as $p | check(($p|join(".")); getpath($p))[]]
' "$SCHEMA")

COUNT=$(echo "$ISSUES" | jq 'length')

if [[ "$COUNT" -gt 0 ]]; then
  echo "[schema-strict-check] $COUNT issue(s) in $SCHEMA:" >&2
  echo "$ISSUES" | jq -r '.[] | "  [\(.rule)] at \"\(.path)\": \(.detail)"' >&2
  echo "$ISSUES"
  exit 1
fi

echo "[schema-strict-check] OK: $SCHEMA" >&2
exit 0
