#!/usr/bin/env bash
# provider.sh : VM 服务商接口分发器（脱敏收录自运维脚本；bash 3.2 / BSD 工具兼容）。
# 用法：provider.sh <服务商 id> <动作> [参数...]      provider.sh --list      列出注册表里的服务商 id
#
# 注册表 = WORKRO_VM_PROVIDERS_DIR（未设则默认本脚本同目录 providers/<id>.sh；覆盖值须为非根目录绝对路径且不含 .. 与符号链接）。
# 环境：WORKRO_VM_PROVIDERS_DIR（可选）、PROVIDER_REPO（改动/使用机器的动作必填）、PROVIDER_CALL（可选调用标签）。
# 硬拦截复判：create / exec / job-* / push / pull 每次调用前经 ../legion/policy.sh 确认
#   PROVIDER_REPO 非 local_only 且显式在允许上云清单内，否则 rc 2、零外部请求（失败即关闭）。
set -u
VMP_HERE="$(cd "$(dirname "$0")" && pwd -P)"
if [ -n "${WORKRO_VM_PROVIDERS_DIR:-}" ]; then
  case "${WORKRO_VM_PROVIDERS_DIR}" in
    /*) ;;
    *) echo "provider: WORKRO_VM_PROVIDERS_DIR 须为绝对路径" >&2; exit 2 ;;
  esac
  case "${WORKRO_VM_PROVIDERS_DIR}" in
    /|*'/..'*|*'../'*|*'/..') echo "provider: WORKRO_VM_PROVIDERS_DIR 非法" >&2; exit 2 ;;
  esac
  [ ! -L "${WORKRO_VM_PROVIDERS_DIR}" ] && [ -d "${WORKRO_VM_PROVIDERS_DIR}" ] || {
    echo "provider: WORKRO_VM_PROVIDERS_DIR 须为真实目录（拒绝符号链接）" >&2
    exit 2
  }
  PROV_DIR="${WORKRO_VM_PROVIDERS_DIR}"
else
  PROV_DIR="${VMP_HERE}/providers"
fi

if [ "${1:-}" = "--list" ]; then
  for f in "${PROV_DIR}"/*.sh; do
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    b=$(basename "$f" .sh)
    case "$b" in ""|[!a-z]*|*[!a-z0-9-]*) continue ;; esac
    printf '%s\n' "$b"
  done
  exit 0
fi

PID="${1:-}"; ACT="${2:-}"
[ $# -ge 2 ] || { echo "用法: provider.sh <服务商 id> <动作> [参数...] | --list" >&2; exit 2; }
shift 2
case "$PID" in ""|[!a-z]*|*[!a-z0-9-]*) echo "provider: 服务商 id 非法：${PID}" >&2; exit 2 ;; esac
[ "${#PID}" -le 32 ] || { echo "provider: 服务商 id 过长" >&2; exit 2; }
case "$ACT" in
  accounts|caps|create|exec|exec-json|exec-stdin|job-start|job-wait|job-kill|push|pull|delete|list|list-age|slots|cost) ;;
  *) echo "provider: 未知动作：${ACT}" >&2; exit 2 ;;
esac
PF="${PROV_DIR}/${PID}.sh"
[ -f "$PF" ] && [ ! -L "$PF" ] || { echo "provider: 服务商 ${PID} 不在注册表" >&2; exit 2; }

case "$ACT" in
  create|exec|exec-json|exec-stdin|job-start|job-wait|job-kill|push|pull)
    POLICY_SH="${VMP_HERE}/../legion/policy.sh"
    [ -f "$POLICY_SH" ] && [ ! -L "$POLICY_SH" ] || { echo "provider: 缺 policy.sh，按 local_only 拒绝" >&2; exit 2; }
    # shellcheck disable=SC1090
    . "$POLICY_SH"
    if [ -z "${PROVIDER_REPO:-}" ] || [ "$(repo_local_only "${PROVIDER_REPO}")" != false ]; then
      echo "provider: 仓 ${PROVIDER_REPO:-<未给>} 标为「只在本机处理」（或 repo-policy 不可用，失败即关闭），${PID}/${ACT} 已被拦截，未发出任何外部请求" >&2
      exit 2
    fi
    if ! repo_cloud_listed "${PROVIDER_REPO}"; then
      echo "provider: 仓 ${PROVIDER_REPO} 不在允许上云的仓库清单内（未知仓硬拦截，失败即关闭），${PID}/${ACT} 已被拦截，未发出任何外部请求" >&2
      exit 2
    fi ;;
esac

exec bash "$PF" "$ACT" "$@"
